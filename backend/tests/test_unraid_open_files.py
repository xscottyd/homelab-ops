"""Open-files helper and parser contract for Unraid (Wave 3A / A3 part 1).

Everything here is synthetic: the host helper is imported by path and its
``/proc`` reader is exercised against temporary fixture trees, never a live
host. The parser tests prove malformed or missing data is an actionable
``AdapterError`` rather than a healthy empty list.
"""

from __future__ import annotations

import importlib.util
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.adapters.base import AdapterError
from app.services import unraid_open_files as parser

REPO_ROOT = Path(__file__).resolve().parents[2]
AGENT_PATH = REPO_ROOT / "deploy" / "unraid" / "open-files-agent.py"


def _load_agent():
    spec = importlib.util.spec_from_file_location("unraid_open_files_agent", AGENT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


agent = _load_agent()  # noqa: S101 - import by path for a hyphenated deploy script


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
    with pytest.raises(AdapterError) as caught:
        parser.parse_command_result(b"x" * (parser.MAX_OUTPUT_BYTES + 1), b"", 0)
    assert caught.value.code == "unraid_open_files_output_too_large"


def test_command_result_success_uses_the_same_validator() -> None:
    snapshot = parser.parse_command_result(_json_document([_entry()]).encode(), b"", 0)
    assert snapshot.count == 1
    assert snapshot.files[0].share == "share"


def test_permission_error_from_the_helper_is_actionable() -> None:
    with pytest.raises(AdapterError) as caught:
        parser.parse_command_result(
            "",
            "open-files-agent: permission denied reading /proc\n",
            1,
        )
    error = caught.value
    assert error.code == "unraid_open_files_command_failed"
    assert "permission denied" in error.message.lower()
    assert "restricted Unraid account" in error.hint


def test_other_helper_failure_is_actionable() -> None:
    with pytest.raises(AdapterError) as caught:
        parser.parse_command_result("", "smbstatus exploded\ntraceback line", 2)
    error = caught.value
    assert error.code == "unraid_open_files_command_failed"
    assert "exit status 2" in error.message
    assert "\n" not in error.message


def test_non_utf8_and_empty_command_output_are_rejected() -> None:
    with pytest.raises(AdapterError) as caught:
        parser.parse_command_result(b"\xff\xfe", b"", 0)
    assert caught.value.code == "unraid_open_files_invalid"
    with pytest.raises(AdapterError):
        parser.parse_command_result("", "", 0)
    with pytest.raises(AdapterError) as caught:
        parser.parse_command_result("", "warning only", 0)
    assert caught.value.code == "unraid_open_files_command_failed"


def test_transport_limits_are_documented_constants() -> None:
    assert parser.MAX_ENTRIES == 200
    assert parser.SSH_TIMEOUT_SECONDS >= 10
    assert parser.MAX_OUTPUT_BYTES > 0


# ---------------------------------------------------------------------------
# Host helper pure functions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/mnt/user/share/example", "share"),
        ("/mnt/user/media/films/a.mkv", "media"),
        ("/mnt/user/share", None),
        ("/mnt/user/", None),
        ("/mnt/user/../etc/passwd", None),
        ("/mnt/user/share/../other/file", None),
        ("/tmp/not-the-array", None),
        ("/var/run/socket", None),
        (None, None),
    ],
)
def test_helper_share_derivation(path: Any, expected: str | None) -> None:
    assert agent.share_of(path) == expected


def test_helper_filters_paths_and_maps_metadata() -> None:
    records = [
        {"pid": 2, "process": "smbd", "path": "/mnt/user/media/film.mkv"},
        {"pid": 1, "process": "smbd", "path": "/var/run/nmbd.sock"},
        {"pid": 3, "process": "smbd", "path": "/mnt/user/media/deleted.tmp (deleted)"},
        {"pid": 4, "process": "nfsd", "path": "/mnt/user/backups/set.tar"},
    ]
    payload = agent.build_report(
        records,
        users={2: "alice", "4": "bob"},
        modes={2: "rw"},
        generated_at="2026-12-15T00:00:00Z",
    )
    assert set(payload) == {"generated_at", "truncated", "files"}
    assert payload["truncated"] is False
    assert [one["pid"] for one in payload["files"]] == [4, 2]
    assert payload["files"][0] == {
        "pid": 4, "process": "nfsd", "user": "bob", "mode": None,
        "path": "/mnt/user/backups/set.tar", "share": "backups",
    }
    assert payload["files"][1] == {
        "pid": 2, "process": "smbd", "user": "alice", "mode": "rw",
        "path": "/mnt/user/media/film.mkv", "share": "media",
    }
    for one in payload["files"]:
        assert set(one) == {"pid", "process", "user", "mode", "path", "share"}


def test_helper_sorts_deterministically_and_caps_entries() -> None:
    records = [
        {"pid": index + 1, "process": "smbd", "path": f"/mnt/user/share/file-{index:03d}"}
        for index in range(205)
    ]
    forwards = agent.build_report(list(records), generated_at="2026-12-15T00:00:00Z")
    backwards = agent.build_report(list(reversed(records)), generated_at="2026-12-15T00:00:00Z")
    assert forwards == backwards
    assert forwards["truncated"] is True
    assert len(forwards["files"]) == 200
    assert forwards["files"][0]["path"] == "/mnt/user/share/file-000"

    exact = agent.build_report(records[:200], generated_at="2026-12-15T00:00:00Z")
    assert exact["truncated"] is False
    assert len(exact["files"]) == 200

    # The rendered JSON is stable and parseable.
    rendered = agent.render_json(forwards)
    assert rendered == agent.render_json(backwards)
    assert json.loads(rendered) == forwards


def test_helper_smbstatus_parsers_and_absence() -> None:
    brief = (
        "Samba version 4.19.0\n"
        "PID     Username     Group        Machine\n"
        "----------------------------------------\n"
        "1234    nobody       nogroup      (ipv4:192.0.2.10:50000)\n"
        "bad row here\n"
    )
    locks = (
        "Locked files:\n"
        "Pid     Uid      DenyMode   Access    R/W      Oplock   SharePath   Name\n"
        "1234    65534    DENY_NONE  0x100081  RDONLY   NONE     /mnt/user/share  file\n"
        "5678    65534    DENY_NONE  0x120089  RDWR     NONE     /mnt/user/share  other\n"
    )
    assert agent.parse_smbstatus_brief(brief) == {1234: "nobody"}
    assert agent.parse_smbstatus_locks(locks) == {1234: "r", 5678: "rw"}

    calls: list[list[str]] = []

    class Result:
        returncode = 0
        stdout = ""

    def fake_run(args: list[str], **kwargs: Any) -> Result:
        calls.append(args)
        result = Result()
        result.stdout = brief if args[-1] == "-b" else locks
        return result

    users, modes = agent.read_smbstatus(fake_run)
    assert calls == [["smbstatus", "-b"], ["smbstatus", "-L"]]
    assert users == {1234: "nobody"}
    assert modes == {1234: "r", 5678: "rw"}

    def missing(args: list[str], **kwargs: Any) -> Result:
        raise FileNotFoundError("smbstatus")

    assert agent.read_smbstatus(missing) == ({}, {})

    def failed(args: list[str], **kwargs: Any) -> Result:
        result = Result()
        result.returncode = 1
        return result

    assert agent.read_smbstatus(failed) == ({}, {})


def test_scan_proc_paths_ignores_non_array_and_races(tmp_path: Path) -> None:
    proc = tmp_path / "proc"

    def add_pid(pid: str, comm: str | None, fds: dict[str, str]) -> None:
        base = proc / pid
        (base / "fd").mkdir(parents=True)
        if comm is not None:
            (base / "comm").write_text(comm + "\n", encoding="utf-8")
        for fd, target in fds.items():
            os.symlink(target, base / "fd" / fd)

    add_pid("123", "smbd", {
        "0": "/mnt/user/share/example",
        "1": "/var/run/foo.sock",
        "2": "/mnt/user/share/vanished",
        "3": "pipe:[123]",
        "4": "/mnt/user/media/file (deleted)",
    })
    add_pid("456", None, {"0": "/mnt/user/backups/set.tar"})
    # A PID whose fd directory disappears before it can be listed.
    (proc / "999" / "fd").mkdir(parents=True)
    # A PID whose fd directory refuses permission.
    (proc / "789" / "fd").mkdir(parents=True)
    (proc / "not-a-pid").mkdir()

    real_listdir = os.listdir
    real_readlink = os.readlink

    def fake_listdir(path: str) -> list[str]:
        if path.endswith(os.path.join("999", "fd")):
            raise FileNotFoundError(path)
        if path.endswith(os.path.join("789", "fd")):
            raise PermissionError(path)
        return real_listdir(path)

    def fake_readlink(path: str) -> str:
        if path.endswith(os.path.join("123", "fd", "2")):
            raise FileNotFoundError(path)
        return real_readlink(path)

    records = agent.scan_proc_paths(str(proc), readlink=fake_readlink, listdir=fake_listdir)
    assert records == [
        {"pid": 123, "process": "smbd", "path": "/mnt/user/share/example"},
        {"pid": 456, "process": None, "path": "/mnt/user/backups/set.tar"},
    ]


def test_scan_proc_paths_propagates_root_permission_error() -> None:
    def denied(path: str) -> list[str]:
        raise PermissionError(path)

    with pytest.raises(PermissionError):
        agent.scan_proc_paths("/proc", listdir=denied)


def test_helper_main_reports_permission_denied_on_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def denied() -> list[dict[str, Any]]:
        raise PermissionError("/proc")

    monkeypatch.setattr(agent, "scan_proc_paths", denied)
    assert agent.main(["--anything"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "permission denied" in captured.err
    assert len(captured.err) < 200


def test_helper_main_writes_bounded_json_with_injected_scan(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        agent,
        "scan_proc_paths",
        lambda: [{"pid": 7, "process": "smbd", "path": "/mnt/user/share/example"}],
    )
    monkeypatch.setattr(agent, "read_smbstatus", lambda: ({7: "nobody"}, {7: "r"}))
    assert agent.main(["ignored", "arguments"]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert captured.err == ""
    assert set(payload) == {"generated_at", "truncated", "files"}
    assert payload["files"] == [{
        "pid": 7,
        "process": "smbd",
        "user": "nobody",
        "mode": "r",
        "path": "/mnt/user/share/example",
        "share": "share",
    }]
    assert payload["truncated"] is False
    assert payload["generated_at"].endswith("Z")
