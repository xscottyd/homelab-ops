"""Open-files helper and parser contract for Unraid (Wave 3A / A3 part 1).

Everything here is synthetic: responses and HTTP results are built in
tests, never read from a live host. The parser tests prove malformed or
missing data is an actionable ``AdapterError`` rather than a healthy empty
list.
"""

from __future__ import annotations

import inspect
import json
import logging
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import respx

from app.adapters.base import AdapterError, Context
from app.services import unraid_open_files as parser


def _entry(
    *,
    pid: Any = 123,
    process: Any = "smbd",
    user: Any = "nobody",
    mode: Any = "r",
    path: str = "/mnt/user/share/example",
    share: Any = "share",
) -> dict[str, Any]:
    return {
        "pid": pid,
        "process": process,
        "user": user,
        "mode": mode,
        "path": path,
        "share": share,
    }


def _document(
    files: list[Any] | None = None,
    *,
    truncated: bool = False,
    generated_at: str = "2026-12-15T00:00:00Z",
) -> dict[str, Any]:
    return {
        "generated_at": generated_at,
        "truncated": truncated,
        "files": [] if files is None else files,
    }


def _json_document(files: list[Any] | None = None, **kwargs: Any) -> str:
    return json.dumps(_document(files, **kwargs))


# ---------------------------------------------------------------------------
# Parser contract
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["", "   \n\t"])
def test_empty_output_is_an_error_not_an_empty_list(text: str) -> None:
    with pytest.raises(AdapterError) as caught:
        parser.parse_output(text)
    assert caught.value.code == "unraid_open_files_invalid"


def test_malformed_json_is_rejected() -> None:
    with pytest.raises(AdapterError) as caught:
        parser.parse_output('{"generated_at": ')
    assert caught.value.code == "unraid_open_files_invalid"


@pytest.mark.parametrize("root", ["[]", '"text"', "123", "null", "true"])
def test_non_object_root_is_rejected(root: str) -> None:
    with pytest.raises(AdapterError, match="root must be an object"):
        parser.parse_output(root)


def test_non_list_files_is_rejected() -> None:
    doc = _document()
    doc["files"] = {"pid": 1}
    with pytest.raises(AdapterError, match="files must be a JSON array"):
        parser.parse_output(json.dumps(doc))


def test_missing_and_extra_root_keys_are_rejected() -> None:
    missing = _document()
    del missing["truncated"]
    with pytest.raises(AdapterError, match="missing keys"):
        parser.parse_output(json.dumps(missing))
    extra = {**_document(), "unexpected": True}
    with pytest.raises(AdapterError, match="unexpected keys"):
        parser.parse_output(json.dumps(extra))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("generated_at", 123),
        ("generated_at", "not-a-date"),
        ("generated_at", "2026-12-15T00:00:00"),
        ("truncated", "false"),
        ("truncated", 0),
        ("files", None),
    ],
)
def test_invalid_root_field_types_are_rejected(field: str, value: Any) -> None:
    doc = _document()
    doc[field] = value
    with pytest.raises(AdapterError):
        parser.parse_output(json.dumps(doc))


def test_valid_document_parses_to_typed_snapshot() -> None:
    snapshot = parser.parse_output(_json_document([_entry()]))
    assert snapshot.generated_at == datetime(2026, 12, 15, tzinfo=UTC)
    assert snapshot.truncated is False
    assert snapshot.count == 1
    assert snapshot.files[0] == parser.OpenFile(
        pid=123,
        process="smbd",
        user="nobody",
        mode="r",
        path="/mnt/user/share/example",
        share="share",
    )


def test_nullable_metadata_fields_are_accepted() -> None:
    snapshot = parser.parse_output(_json_document([_entry(process=None, user=None, mode=None, share=None)]))
    one = snapshot.files[0]
    assert (one.process, one.user, one.mode) == (None, None, None)
    assert one.share == "share", "share is always re-derived from the path"


def test_share_is_re_derived_and_helper_share_is_not_trusted() -> None:
    files = [
        _entry(path="/mnt/user/media/films/a.mkv", share="wrong"),
        _entry(pid=124, path="/mnt/user/backups/daily.tar", share=None),
        _entry(pid=125, path="/mnt/user/media", share="pretend"),
    ]
    snapshot = parser.parse_output(_json_document(files))
    assert [one.share for one in snapshot.files] == ["media", "backups", None]


@pytest.mark.parametrize(
    "path",
    [
        "/etc/passwd",
        "/mnt/user/../etc/passwd",
        "/mnt/user/share/../../etc/shadow",
        "/mnt/user/",
        "/mnt//user/share/file",
        "relative/path",
    ],
)
def test_non_array_or_unsafe_paths_are_rejected(path: str) -> None:
    with pytest.raises(AdapterError) as caught:
        parser.parse_output(_json_document([_entry(path=path)]))
    assert caught.value.code == "unraid_open_files_invalid"


def test_a_vanished_pid_is_not_invented_when_the_helper_omits_it() -> None:
    # The helper drops vanished PIDs; what remains must parse cleanly and only
    # carry the entries the helper actually reported.
    snapshot = parser.parse_output(_json_document([_entry(pid=999)]))
    assert [one.pid for one in snapshot.files] == [999]
    with pytest.raises(AdapterError):
        parser.parse_output(_json_document([_entry(pid=None)]))


def test_long_path_is_refused_rather_than_truncated() -> None:
    path = "/mnt/user/share/" + ("a" * (parser.MAX_PATH_LENGTH + 1))
    with pytest.raises(AdapterError, match="longer than"):
        parser.parse_output(_json_document([_entry(path=path)]))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("pid", "123"),
        ("pid", True),
        ("pid", 0),
        ("pid", -5),
        ("process", 5),
        ("user", ["nobody"]),
        ("mode", {}),
        ("share", 1),
        ("path", None),
        ("path", 7),
    ],
)
def test_invalid_entry_field_types_are_rejected(field: str, value: Any) -> None:
    entry = _entry()
    entry[field] = value
    with pytest.raises(AdapterError):
        parser.parse_output(_json_document([entry]))


def test_missing_and_extra_entry_keys_are_rejected() -> None:
    missing = _entry()
    del missing["mode"]
    with pytest.raises(AdapterError, match="missing keys"):
        parser.parse_output(_json_document([missing]))
    extra = {**_entry(), "extra": "field"}
    with pytest.raises(AdapterError, match="unexpected keys"):
        parser.parse_output(_json_document([extra]))


def test_exactly_two_hundred_entries_are_not_truncated() -> None:
    files = [_entry(pid=index + 1, path=f"/mnt/user/share/file-{index}") for index in range(200)]
    snapshot = parser.parse_output(_json_document(files))
    assert snapshot.count == 200
    assert snapshot.truncated is False


def test_more_than_two_hundred_entries_truncate_and_mark_truncated() -> None:
    files = [_entry(pid=index + 1, path=f"/mnt/user/share/file-{index}") for index in range(205)]
    snapshot = parser.parse_output(_json_document(files))
    assert snapshot.count == 200
    assert snapshot.truncated is True
    assert snapshot.files[-1].path == "/mnt/user/share/file-199"


def test_helper_truncated_flag_is_preserved() -> None:
    snapshot = parser.parse_output(_json_document([_entry()], truncated=True))
    assert snapshot.truncated is True


def test_oversized_output_is_rejected() -> None:
    oversized = " " * (parser.MAX_OUTPUT_BYTES + 1)
    with pytest.raises(AdapterError) as caught:
        parser.parse_output(oversized)
    assert caught.value.code == "unraid_open_files_output_too_large"


def test_transport_limits_are_documented_constants() -> None:
    assert parser.MAX_ENTRIES == 200
    assert parser.OPEN_FILES_TIMEOUT_SECONDS >= 10
    assert parser.MAX_OUTPUT_BYTES > 0
    for removed in (
        "SshConfig",
        "SSH_BINARY",
        "FORCED_COMMAND",
        "SSH_CONNECT_TIMEOUT_SECONDS",
        "SSH_TIMEOUT_SECONDS",
        "build_ssh_argv",
        "build_ssh_command",
        "parse_command_result",
    ):
        assert not hasattr(parser, removed), removed


# ---------------------------------------------------------------------------
# HTTP transport to the homelab-ops Unraid plugin listener (A4)
# ---------------------------------------------------------------------------

TOKEN = "example-open-files-token-do-not-log"
SECRET_SENTINELS = (TOKEN,)


def _context() -> Context:
    return Context(httpx.AsyncClient())


CONFIG: dict[str, Any] = {
    "url": "https://tower.example.com",
    "api_key": "example-graphql-key",
    "open_files_token": TOKEN,
}
ENDPOINT = "https://tower.example.com:8443/open-files.php"
_MISSING = object()


def test_derived_url_uses_integration_host_on_plugin_port() -> None:
    settings = parser.validate_config(CONFIG)
    assert settings == parser.OpenFilesConfig(base_url="https://tower.example.com:8443", token=TOKEN)
    assert parser.endpoint_url(settings) == ENDPOINT
    assert parser.request_headers(settings) == {
        "X-Homelab-Ops-Token": TOKEN,
        "Accept": "application/json",
    }


def test_token_is_stripped_and_explicit_url_is_normalized() -> None:
    settings = parser.validate_config({
        **CONFIG,
        "open_files_token": f"  {TOKEN}  ",
        "open_files_url": "https://unraid.example.net:9123/",
    })
    assert settings.token == TOKEN
    assert settings.base_url == "https://unraid.example.net:9123"
    assert parser.endpoint_url(settings) == "https://unraid.example.net:9123/open-files.php"


@pytest.mark.parametrize(
    "integration_url",
    [
        "https://tower.example.com",
        "http://tower.example.com",
        "http://tower.example.com:8080",
        "https://tower.example.com/",
    ],
)
def test_derived_url_always_uses_https_on_plugin_port(integration_url: str) -> None:
    settings = parser.validate_config({**CONFIG, "url": integration_url})
    assert settings.base_url == "https://tower.example.com:8443"


def test_plain_http_helper_url_is_refused_with_https_hint() -> None:
    with pytest.raises(AdapterError) as caught:
        parser.validate_config({**CONFIG, "open_files_url": "http://tower:8443"})
    error = caught.value
    assert error.code == "unraid_open_files_config_invalid"
    assert "https" in error.hint.lower() and "8443" in error.hint


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://tower:8443", "https://tower:8443"),
        ("https://tower", "https://tower:8443"),
        ("https://tower.example.com", "https://tower.example.com:8443"),
        ("https://tower.example.com/", "https://tower.example.com:8443"),
        ("https://tower.example.com:9443", "https://tower.example.com:9443"),
        ("https://192.0.2.10", "https://192.0.2.10:8443"),
        ("https://[2001:db8::10]:9443", "https://[2001:db8::10]:9443"),
    ],
)
def test_explicit_helper_url_ports_and_normalization(value: str, expected: str) -> None:
    settings = parser.validate_config({**CONFIG, "open_files_url": value})
    assert settings.base_url == expected


def test_explicit_helper_url_wins_even_when_integration_url_is_unusable() -> None:
    settings = parser.validate_config({
        "url": "",
        "open_files_token": TOKEN,
        "open_files_url": "https://unraid.example.net",
    })
    assert settings.base_url == "https://unraid.example.net:8443"


@pytest.mark.parametrize(
    "value",
    [
        "http://tower:8099",
        "http://tower:8443",
        "http://tower",
        "ftp://tower:8443",
        "tower:8443",
        "https://",
        "https://user@tower:8443",
        "https://user:pass@tower:8443",
        "https://tower:8443/open-files.php",
        "https://tower:8443/api",
        "https://tower:8443?x=1",
        "https://tower:8443/?x=1",
        "https://tower:8443#fragment",
        "https://tower:0",
        "https://tower:65536",
        "https://tower:-1",
        "https://tower:notaport",
        "https://host name:8443",
        "https://host\treboot:8443",
        "https://[2001:db8::10",
        "https://host/path",
        "https://host\nreboot",
    ],
)
def test_invalid_explicit_helper_url_is_refused(value: str) -> None:
    with pytest.raises(AdapterError) as caught:
        parser.validate_config({**CONFIG, "open_files_url": value})
    assert caught.value.code == "unraid_open_files_config_invalid"


@pytest.mark.parametrize(
    "value",
    [
        "",
        "ftp://tower.example.com",
        "tower.example.com",
        "https://user@tower.example.com",
        "http://user:pass@tower.example.com",
        "https://tower.example.com/unraid",
        "http://tower.example.com/?x=1",
        "https://tower.example.com#fragment",
        "https://tower.example.com:0",
        "http://tower.example.com:99999",
    ],
)
def test_invalid_or_missing_integration_url_cannot_derive_a_base_url(value: Any) -> None:
    with pytest.raises(AdapterError) as caught:
        parser.validate_config({**CONFIG, "url": value})
    assert caught.value.code == "unraid_open_files_config_invalid"


@pytest.mark.parametrize(
    "value",
    [
        _MISSING,
        None,
        "",
        "   \n\t",
        123,
        "x" * 513,
        "line\nbreak",
        "carriage\rreturn",
        "nul\x00byte",
        "delete\x7fchar",
    ],
)
def test_missing_or_invalid_token_is_refused_with_the_token_path(value: Any) -> None:
    config = dict(CONFIG)
    if value is _MISSING:
        config.pop("open_files_token", None)
    else:
        config["open_files_token"] = value
    with pytest.raises(AdapterError) as caught:
        parser.validate_config(config)
    error = caught.value
    assert error.code == "unraid_open_files_config_invalid"
    assert "/boot/config/plugins/homelab-ops/token" in error.hint


def test_snapshot_signature_stays_config_and_ctx() -> None:
    assert list(inspect.signature(parser.snapshot).parameters) == ["config", "ctx"]


@respx.mock
async def test_snapshot_get_exact_url_with_token_header_parses_success_json() -> None:
    route = respx.get(ENDPOINT).mock(
        return_value=httpx.Response(200, text=_json_document([_entry()]))
    )
    snapshot = await parser.snapshot(CONFIG, _context())
    assert route.called
    request = route.calls.last.request
    assert request.method == "GET"
    assert str(request.url) == ENDPOINT
    assert request.headers["X-Homelab-Ops-Token"] == TOKEN
    assert request.headers["Accept"] == "application/json"
    assert snapshot.generated_at == datetime(2026, 12, 15, tzinfo=UTC)
    assert snapshot.truncated is False
    assert snapshot.count == 1
    assert snapshot.files[0] == parser.OpenFile(
        pid=123,
        process="smbd",
        user="nobody",
        mode="r",
        path="/mnt/user/share/example",
        share="share",
    )


@respx.mock
async def test_snapshot_uses_explicit_helper_url_endpoint() -> None:
    endpoint = "https://unraid.example.net:9443/open-files.php"
    route = respx.get(endpoint).mock(
        return_value=httpx.Response(200, text=_json_document([_entry()]))
    )
    snapshot = await parser.snapshot({**CONFIG, "open_files_url": "https://unraid.example.net:9443"}, _context())
    assert snapshot.count == 1
    assert route.called
    assert str(route.calls.last.request.url) == endpoint


class RecordingContext:
    """Stand-in Context that records the request arguments snapshot passes."""

    def __init__(self, response: httpx.Response) -> None:
        self.response = response
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        self.calls.append((method, url, dict(kwargs)))
        return self.response


async def test_snapshot_passes_module_timeout_headers_and_adapter_verify_flag() -> None:
    for insecure, verify in ((None, False), (True, False), (False, True)):
        config = dict(CONFIG)
        if insecure is not None:
            config["insecure"] = insecure
        ctx = RecordingContext(httpx.Response(200, text=_json_document([_entry()])))
        snapshot = await parser.snapshot(config, ctx)
        assert snapshot.count == 1
        method, url, kwargs = ctx.calls[0]
        assert method == "GET"
        assert url == ENDPOINT
        assert kwargs["headers"] == {"X-Homelab-Ops-Token": TOKEN, "Accept": "application/json"}
        assert kwargs["timeout"] == parser.OPEN_FILES_TIMEOUT_SECONDS
        assert kwargs["verify"] is verify


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("open_files_url", "ftp://tower:8443"),
        ("open_files_url", "http://tower:8443"),
        ("open_files_url", "https://user:pass@tower:8443"),
        ("open_files_url", "https://tower:8443/open-files.php"),
        ("open_files_url", "https://tower:8443?x=1"),
        ("open_files_token", ""),
        ("open_files_token", _MISSING),
        ("open_files_token", "line\nbreak"),
        ("url", "ftp://tower.example.com"),
    ],
)
@respx.mock
async def test_invalid_config_is_refused_before_any_request(field: str, value: Any) -> None:
    route = respx.get(ENDPOINT).mock(return_value=httpx.Response(200, text=_json_document()))
    config = dict(CONFIG)
    if value is _MISSING:
        config.pop(field, None)
    else:
        config[field] = value
    with pytest.raises(AdapterError) as caught:
        await parser.snapshot(config, _context())
    assert caught.value.code == "unraid_open_files_config_invalid"
    assert not route.called


@respx.mock
@pytest.mark.parametrize("status", [401, 403])
async def test_unauthorized_status_maps_to_actionable_error(status: int) -> None:
    respx.get(ENDPOINT).mock(return_value=httpx.Response(status, text="unauthorized"))
    with pytest.raises(AdapterError) as caught:
        await parser.snapshot(CONFIG, _context())
    error = caught.value
    assert error.code == "open_files_unauthorized"
    assert "refused the token" in error.message.lower()
    assert "/boot/config/plugins/homelab-ops/token" in error.hint
    assert "TLS" in error.hint


@respx.mock
async def test_not_found_maps_to_plugin_missing() -> None:
    respx.get(ENDPOINT).mock(return_value=httpx.Response(404, text="not found"))
    with pytest.raises(AdapterError) as caught:
        await parser.snapshot(CONFIG, _context())
    error = caught.value
    assert error.code == "open_files_plugin_missing"
    assert "not installed" in error.message.lower() and "not running" in error.message.lower()
    assert "deploy/unraid/homelab-ops.plg" in error.hint
    assert "/etc/rc.d/rc.homelab-ops status" in error.hint


@respx.mock
@pytest.mark.parametrize("status", [500, 502, 503])
async def test_other_http_error_maps_to_http_error_with_status(status: int) -> None:
    respx.get(ENDPOINT).mock(return_value=httpx.Response(status, text="broken"))
    with pytest.raises(AdapterError) as caught:
        await parser.snapshot(CONFIG, _context())
    error = caught.value
    assert error.code == "open_files_http_error"
    assert str(status) in error.message


@respx.mock
@pytest.mark.parametrize("error", [httpx.ReadTimeout("slow"), httpx.ConnectTimeout("slow")])
async def test_timeout_maps_to_open_files_timeout(error: httpx.TimeoutException) -> None:
    respx.get(ENDPOINT).mock(side_effect=error)
    with pytest.raises(AdapterError) as caught:
        await parser.snapshot(CONFIG, _context())
    assert caught.value.code == "open_files_timeout"
    assert "did not answer" in caught.value.message
    assert "8443" in caught.value.hint
    assert "TLS" in caught.value.hint


@respx.mock
async def test_connect_error_maps_to_unavailable_not_an_empty_list() -> None:
    respx.get(ENDPOINT).mock(side_effect=httpx.ConnectError("connection refused"))
    with pytest.raises(AdapterError) as caught:
        await parser.snapshot(CONFIG, _context())
    assert caught.value.code == "unraid_open_files_unavailable"
    assert "could not be reached" in caught.value.message
    assert "8443" in caught.value.hint
    assert "insecure" in caught.value.hint.lower()


@respx.mock
async def test_certificate_verification_failure_maps_to_open_files_tls() -> None:
    import ssl

    failure = httpx.ConnectError("certificate verify failed")
    failure.__cause__ = ssl.SSLCertVerificationError("certificate verify failed")
    respx.get(ENDPOINT).mock(side_effect=failure)
    with pytest.raises(AdapterError) as caught:
        await parser.snapshot({**CONFIG, "insecure": False}, _context())
    error = caught.value
    assert error.code == "open_files_tls"
    assert "certificate" in error.message.lower()
    assert "insecure" in error.hint.lower() or "Ignore TLS errors" in error.hint
    assert "8443" in error.hint


@respx.mock
async def test_oversized_response_body_is_refused() -> None:
    respx.get(ENDPOINT).mock(
        return_value=httpx.Response(200, content=b"x" * (parser.MAX_OUTPUT_BYTES + 1))
    )
    with pytest.raises(AdapterError) as caught:
        await parser.snapshot(CONFIG, _context())
    assert caught.value.code == "unraid_open_files_output_too_large"


@respx.mock
async def test_html_response_is_parse_invalid_and_never_invented_data() -> None:
    respx.get(ENDPOINT).mock(
        return_value=httpx.Response(200, text="<html><body>Login</body></html>")
    )
    with pytest.raises(AdapterError) as caught:
        await parser.snapshot(CONFIG, _context())
    assert caught.value.code == "unraid_open_files_invalid"
    assert "not valid JSON" in caught.value.message


@respx.mock
async def test_empty_response_body_is_parse_invalid() -> None:
    respx.get(ENDPOINT).mock(return_value=httpx.Response(200, text="   "))
    with pytest.raises(AdapterError) as caught:
        await parser.snapshot(CONFIG, _context())
    assert caught.value.code == "unraid_open_files_invalid"


@respx.mock
async def test_auth_failed_exception_maps_to_unauthorized() -> None:
    from app.adapters.base import AuthFailed

    class AuthFailingContext:
        async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
            raise AuthFailed(status=401)

    with pytest.raises(AdapterError) as caught:
        await parser.snapshot(CONFIG, AuthFailingContext())
    assert caught.value.code == "open_files_unauthorized"


@respx.mock
async def test_token_never_appears_in_errors_or_logs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)

    def assert_clean(text: str) -> None:
        assert not any(sentinel in text for sentinel in SECRET_SENTINELS)
        assert "X-Homelab-Ops-Token" not in text

    with pytest.raises(AdapterError) as invalid:
        await parser.snapshot({**CONFIG, "open_files_url": "https://tower:8443/path"}, _context())
    assert invalid.value.code == "unraid_open_files_config_invalid"
    assert_clean(str(invalid.value))
    assert_clean(invalid.value.hint)

    route = respx.get(ENDPOINT).mock(
        side_effect=[
            httpx.Response(401, text="unauthorized"),
            httpx.Response(404, text="missing"),
            httpx.Response(500, text="boom"),
            httpx.Response(200, text="<html>nope</html>"),
            httpx.Response(200, text=_json_document([_entry()])),
        ]
    )
    for expected_code in (
        "open_files_unauthorized",
        "open_files_plugin_missing",
        "open_files_http_error",
        "unraid_open_files_invalid",
    ):
        with pytest.raises(AdapterError) as failed:
            await parser.snapshot(CONFIG, _context())
        assert failed.value.code == expected_code
        assert_clean(str(failed.value))
        assert_clean(failed.value.hint)
        assert_clean(repr(failed.value.__cause__))

    snapshot = await parser.snapshot(CONFIG, _context())
    assert snapshot.count == 1
    assert route.call_count == 5
    assert_clean(caplog.text)
    assert "unraid open-files request failed: unauthorized" in caplog.text
    assert "unraid open-files request failed: plugin_missing" in caplog.text
    assert "unraid open-files request failed: http_error" in caplog.text


@respx.mock
async def test_timeout_and_connect_errors_never_leak_the_token(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    respx.get(ENDPOINT).mock(
        side_effect=[httpx.ReadTimeout("slow"), httpx.ConnectError("refused")]
    )
    with pytest.raises(AdapterError) as timed_out:
        await parser.snapshot(CONFIG, _context())
    assert timed_out.value.code == "open_files_timeout"
    assert TOKEN not in str(timed_out.value) and TOKEN not in timed_out.value.hint

    with pytest.raises(AdapterError) as unreachable:
        await parser.snapshot(CONFIG, _context())
    assert unreachable.value.code == "unraid_open_files_unavailable"
    assert TOKEN not in str(unreachable.value) and TOKEN not in unreachable.value.hint
    assert TOKEN not in caplog.text
