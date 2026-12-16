"""Parser, validation and HTTP transport for the Unraid bounded open-files helper.

The homelab-ops Unraid plugin (``deploy/unraid/homelab-ops.plg``) runs a
root-owned HTTPS listener on port 8443 (reusing Unraid's own TLS
certificate) that reads ``/proc/<pid>/fd`` and exposes
``GET /open-files.php`` with the ``X-Homelab-Ops-Token`` header. This module
turns its bounded JSON document into a typed :class:`OpenFiles` snapshot for
the Unraid adapter and refuses anything malformed instead of presenting a
healthy empty list.

The transport validates the connection fields first, then asks the listener
over HTTP through the adapter's ``Context.request``. The timeout is bounded by
:data:`OPEN_FILES_TIMEOUT_SECONDS` and the answer by
:data:`MAX_OUTPUT_BYTES` before the body text is handed to
:func:`parse_output`.

Path-length policy: a path longer than :data:`MAX_PATH_LENGTH` characters is
**refused** with an :class:`AdapterError` rather than truncated, because a
truncated path would name a different file. Entry count is capped at
:data:`MAX_ENTRIES`; entries beyond the cap are dropped and ``truncated`` is
set to ``True``.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import ssl
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..adapters.base import AdapterError, AuthFailed, Context, Unreachable

logger = logging.getLogger(__name__)

#: Hard cap on entries returned to the widget.
MAX_ENTRIES = 200
#: A path longer than this is refused (never truncated).
MAX_PATH_LENGTH = 4096
#: Bound for process, user, mode and share strings.
MAX_TEXT_LENGTH = 256
#: Bound for the helper's whole response document.
MAX_OUTPUT_BYTES = 1024 * 1024
#: Timeout the open-files request must use.
OPEN_FILES_TIMEOUT_SECONDS = 10.0
#: Only paths under this root are ever accepted.
USER_ROOT = "/mnt/user/"
#: Port the homelab-ops Unraid plugin listener uses when none is given.
DEFAULT_OPEN_FILES_PORT = 8443

#: Plain DNS label or IP label in a hostname (no shell or URL punctuation).
_PLAIN_HOST_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9])?$")

_TOKEN_HINT = (
    "Paste the token from /boot/config/plugins/homelab-ops/token on the Unraid host; "
    "the homelab-ops Unraid plugin writes it there."
)
_URL_HINT = (
    "Set the open-files helper URL to https://<host>:8443, or leave it empty to use the "
    "host from URL on port 8443; see docs/setup/unraid.md."
)
_HTTPS_HINT = (
    "Use https://<unraid-host>:8443 for the open-files helper URL; plain HTTP is refused."
)
_TLS_HINT = (
    "The Unraid HTTPS certificate on port 8443 is usually self-signed: trust it or turn on "
    "Ignore TLS errors (insecure) for this integration; a TLS trust problem shows up as a "
    "connection error when verification is on; see docs/setup/unraid.md."
)

_ROOT_KEYS = frozenset({"generated_at", "truncated", "files"})
_ENTRY_KEYS = frozenset({"pid", "process", "user", "mode", "path", "share"})


@dataclass(frozen=True)
class OpenFile:
    """One validated open file reported by the Unraid helper."""

    pid: int
    process: str | None
    user: str | None
    mode: str | None
    path: str
    share: str | None


@dataclass(frozen=True)
class OpenFiles:
    """Validated helper snapshot, ready for a widget to render."""

    generated_at: datetime
    truncated: bool
    files: tuple[OpenFile, ...]

    @property
    def count(self) -> int:
        return len(self.files)


@dataclass(frozen=True)
class OpenFilesConfig:
    """Validated values needed for one open-files HTTP request."""

    base_url: str
    token: str


def _invalid(detail: str) -> AdapterError:
    return AdapterError(
        f"The Unraid open-files helper returned invalid data: {detail}",
        code="unraid_open_files_invalid",
        hint="Check that the installed open-files helper matches the documented JSON schema.",
    )


def _too_large(detail: str) -> AdapterError:
    return AdapterError(
        f"The Unraid open-files helper returned too much data: {detail}",
        code="unraid_open_files_output_too_large",
        hint="The helper must emit at most 200 entries and a bounded JSON document.",
    )


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def is_reportable_path(path: Any) -> bool:
    """True only for a sane path below ``/mnt/user/``."""
    if not isinstance(path, str) or not path.startswith(USER_ROOT):
        return False
    if len(path) > MAX_PATH_LENGTH:
        return False
    if _has_control_chars(path):
        return False
    rest = path[len(USER_ROOT):]
    if not rest:
        return False
    components = rest.split("/")
    if any(part in ("", ".", "..") for part in components):
        return False
    return True


def derive_share(path: Any) -> str | None:
    """Derive the share from an ``/mnt/user/<share>/...`` prefix.

    The helper's own ``share`` field is never trusted; this is the only
    source of a share name.
    """
    if not is_reportable_path(path):
        return None
    rest = path[len(USER_ROOT):]
    share, slash, tail = rest.partition("/")
    if not slash or not tail:
        return None
    if not share or share in (".", ".."):
        return None
    return share


def _parse_generated_at(value: Any) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise _invalid("generated_at must be an ISO-8601 timestamp string.")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as error:
        raise _invalid("generated_at is not a valid ISO-8601 timestamp.") from error
    if parsed.tzinfo is None:
        raise _invalid("generated_at must include a timezone.")
    return parsed.astimezone(UTC)


def _nullable_text(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise _invalid(f"{field} must be a string or null.")
    if len(value) > MAX_TEXT_LENGTH:
        raise _invalid(f"{field} is longer than {MAX_TEXT_LENGTH} characters.")
    if _has_control_chars(value):
        raise _invalid(f"{field} contains control characters.")
    cleaned = value.strip()
    return cleaned or None


def _validate_path(value: Any, index: int) -> str:
    if not isinstance(value, str) or not value:
        raise _invalid(f"files[{index}].path must be a non-empty string.")
    if len(value) > MAX_PATH_LENGTH:
        raise _invalid(f"files[{index}].path is longer than {MAX_PATH_LENGTH} characters.")
    if not value.startswith(USER_ROOT):
        raise _invalid(f"files[{index}].path is not under {USER_ROOT}.")
    if not is_reportable_path(value):
        raise _invalid(f"files[{index}].path is not a valid path under {USER_ROOT}.")
    return value


def _parse_entry(raw: Any, index: int) -> OpenFile:
    if not isinstance(raw, dict):
        raise _invalid(f"files[{index}] must be a JSON object.")
    keys = set(raw)
    missing = _ENTRY_KEYS - keys
    extra = keys - _ENTRY_KEYS
    if missing:
        raise _invalid(f"files[{index}] is missing keys: {', '.join(sorted(missing))}.")
    if extra:
        raise _invalid(f"files[{index}] has unexpected keys: {', '.join(sorted(extra))}.")

    pid = raw.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise _invalid(f"files[{index}].pid must be a positive integer.")
    process = _nullable_text(raw.get("process"), f"files[{index}].process")
    user = _nullable_text(raw.get("user"), f"files[{index}].user")
    mode = _nullable_text(raw.get("mode"), f"files[{index}].mode")
    path = _validate_path(raw.get("path"), index)
    # Validate the helper's share type, then discard it: derive our own below.
    _nullable_text(raw.get("share"), f"files[{index}].share")
    return OpenFile(
        pid=pid,
        process=process,
        user=user,
        mode=mode,
        path=path,
        share=derive_share(path),
    )


def parse_output(text: str) -> OpenFiles:
    """Strictly parse and validate one helper JSON document.

    Raises :class:`AdapterError` for empty output, oversized output, invalid
    JSON, wrong root/file types, missing or extra keys, invalid timestamps,
    non-``/mnt/user/`` paths and overlong paths.
    """
    if not isinstance(text, str):
        raise _invalid("helper output must be text.")
    if len(text.encode("utf-8", errors="replace")) > MAX_OUTPUT_BYTES:
        raise _too_large(f"output exceeds {MAX_OUTPUT_BYTES} bytes.")
    if not text.strip():
        raise _invalid("the helper returned no output.")
    try:
        payload = json.loads(text)
    except (ValueError, RecursionError) as error:
        raise _invalid("the helper output is not valid JSON.") from error
    if not isinstance(payload, dict):
        raise _invalid("the JSON root must be an object.")
    keys = set(payload)
    missing = _ROOT_KEYS - keys
    extra = keys - _ROOT_KEYS
    if missing:
        raise _invalid(f"the JSON root is missing keys: {', '.join(sorted(missing))}.")
    if extra:
        raise _invalid(f"the JSON root has unexpected keys: {', '.join(sorted(extra))}.")

    generated_at = _parse_generated_at(payload.get("generated_at"))
    truncated = payload.get("truncated")
    if not isinstance(truncated, bool):
        raise _invalid("truncated must be a boolean.")
    raw_files = payload.get("files")
    if not isinstance(raw_files, list):
        raise _invalid("files must be a JSON array.")

    over_cap = len(raw_files) > MAX_ENTRIES
    selected = raw_files[:MAX_ENTRIES]
    files = tuple(_parse_entry(raw, index) for index, raw in enumerate(selected))
    return OpenFiles(
        generated_at=generated_at,
        truncated=truncated or over_cap,
        files=files,
    )


# ---------------------------------------------------------------------------
# HTTP transport configuration
# ---------------------------------------------------------------------------


def _config_invalid(detail: str, *, hint: str = "") -> AdapterError:
    return AdapterError(
        f"The open-files helper connection is not configured correctly: {detail}",
        code="unraid_open_files_config_invalid",
        hint=hint or f"{_TOKEN_HINT} {_URL_HINT}",
    )


def _validated_hostname(value: Any, what: str) -> str:
    """A plain hostname or IP address, with no URL or shell punctuation."""
    if not isinstance(value, str) or not value:
        raise _config_invalid(f"{what} is missing or names no host.", hint=_URL_HINT)
    host = value
    if any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in host):
        raise _config_invalid(f"{what} must not contain whitespace or control characters.", hint=_URL_HINT)
    if host.startswith("-"):
        raise _config_invalid(f"{what} must be a plain hostname or IP address.", hint=_URL_HINT)
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if ":" in host:
        try:
            parsed = ipaddress.ip_address(host)
        except ValueError as error:
            raise _config_invalid(f"{what} must be a plain hostname or IP address, not host:port.", hint=_URL_HINT) from error
        if not isinstance(parsed, ipaddress.IPv6Address):
            raise _config_invalid(f"{what} must be a plain hostname or IP address.", hint=_URL_HINT)
        return str(parsed)
    if len(host) > 253 or host.startswith(".") or ".." in host or "@" in host or "/" in host:
        raise _config_invalid(f"{what} must be a plain hostname or IP address.", hint=_URL_HINT)
    if any(not _PLAIN_HOST_LABEL_RE.match(label) for label in host.split(".")):
        raise _config_invalid(
            f"{what} must be a plain hostname or IP address without URL or shell characters.",
            hint=_URL_HINT,
        )
    return host


def _url_host(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def _validated_url_base(
    value: Any,
    *,
    what: str,
    require_https: bool,
    fixed_port: int | None = None,
) -> str:
    """Parse one base URL and return ``https://<host>:<port>``.

    The URL may not carry userinfo, a path beyond ``/``, a query or a fragment.
    The open-files helper itself is HTTPS only; the integration URL may be
    http or https because only its host is used for the derived helper URL.
    An explicit port must be 1..65535; a missing one becomes the plugin's
    default port 8443.
    """
    if not isinstance(value, str) or not value.strip():
        raise _config_invalid(f"{what} is missing.", hint=_URL_HINT)
    text = value.strip()
    if any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in text):
        raise _config_invalid(f"{what} must not contain whitespace or control characters.", hint=_URL_HINT)
    if "?" in text or "#" in text:
        raise _config_invalid(f"{what} must not include a query or fragment.", hint=_URL_HINT)
    try:
        parsed = urlsplit(text)
    except ValueError as error:
        raise _config_invalid(f"{what} is not a valid URL.", hint=_URL_HINT) from error
    scheme = parsed.scheme.lower()
    if require_https:
        if scheme == "http":
            raise _config_invalid(f"{what} must use https://, not http://.", hint=_HTTPS_HINT)
        if scheme != "https":
            raise _config_invalid(f"{what} must start with https://.", hint=_HTTPS_HINT)
    elif scheme not in ("http", "https"):
        raise _config_invalid(f"{what} must start with http:// or https://.", hint=_URL_HINT)
    if not parsed.netloc:
        raise _config_invalid(f"{what} must include a host.", hint=_URL_HINT)
    if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
        raise _config_invalid(f"{what} must not include a user name or password.", hint=_URL_HINT)
    if parsed.path not in ("", "/"):
        raise _config_invalid(f"{what} must not include a path.", hint=_URL_HINT)
    host = _validated_hostname(parsed.hostname, what)
    try:
        port = parsed.port
    except ValueError as error:
        raise _config_invalid(f"the port of {what} must be a whole number from 1 to 65535.", hint=_URL_HINT) from error
    if port is not None and not 1 <= port <= 65535:
        raise _config_invalid(f"the port of {what} must be a whole number from 1 to 65535.", hint=_URL_HINT)
    if fixed_port is not None:
        port = fixed_port
    elif port is None:
        port = DEFAULT_OPEN_FILES_PORT
    return f"https://{_url_host(host)}:{port}"


def _validated_token(config: dict[str, Any]) -> str:
    value = config.get("open_files_token")
    if value is None or value == "":
        raise _config_invalid("the open-files helper token is missing.", hint=_TOKEN_HINT)
    if not isinstance(value, str):
        raise _config_invalid("the open-files helper token must be text.", hint=_TOKEN_HINT)
    token = value.strip()
    if not token:
        raise _config_invalid("the open-files helper token is missing.", hint=_TOKEN_HINT)
    if len(token) > 512:
        raise _config_invalid("the open-files helper token is longer than 512 characters.", hint=_TOKEN_HINT)
    if _has_control_chars(token):
        raise _config_invalid("the open-files helper token must not contain control characters or line breaks.", hint=_TOKEN_HINT)
    return token


def validate_config(config: dict[str, Any]) -> OpenFilesConfig:
    """Validate the transport fields before any request is sent."""
    if not isinstance(config, dict):
        raise _config_invalid("the connection has no configuration to read.")
    explicit_url = config.get("open_files_url")
    if explicit_url is not None and not (isinstance(explicit_url, str) and not explicit_url.strip()):
        base_url = _validated_url_base(
            explicit_url, what="the open-files helper URL", require_https=True,
        )
    else:
        base_url = _validated_url_base(
            config.get("url"), what="the Unraid URL", require_https=False,
            fixed_port=DEFAULT_OPEN_FILES_PORT,
        )
    token = _validated_token(config)
    return OpenFilesConfig(base_url=base_url, token=token)


def endpoint_url(settings: OpenFilesConfig) -> str:
    """The exact open-files endpoint for the validated connection."""
    return f"{settings.base_url}/open-files.php"


def request_headers(settings: OpenFilesConfig) -> dict[str, str]:
    """The headers sent to the plugin listener, including its token."""
    return {"X-Homelab-Ops-Token": settings.token, "Accept": "application/json"}


def _unauthorized() -> AdapterError:
    return AdapterError(
        "The Unraid open-files helper refused the token.",
        code="open_files_unauthorized",
        hint=(
            "Paste the current token from /boot/config/plugins/homelab-ops/token on the Unraid host. "
            "A TLS trust problem shows up as a connection error when verification is on."
        ),
    )


def _plugin_missing() -> AdapterError:
    return AdapterError(
        "The homelab-ops Unraid plugin is not installed or not running on that host.",
        code="open_files_plugin_missing",
        hint="Install deploy/unraid/homelab-ops.plg on the Unraid host and check /etc/rc.d/rc.homelab-ops status.",
    )


def _http_error(status: int) -> AdapterError:
    return AdapterError(
        f"The Unraid open-files helper answered with HTTP {status}.",
        code="open_files_http_error",
        hint="Check the open-files helper URL and the Unraid system log; see docs/setup/unraid.md.",
    )


def _timeout_error() -> AdapterError:
    return AdapterError(
        f"The Unraid open-files helper did not answer within {OPEN_FILES_TIMEOUT_SECONDS:g} seconds.",
        code="open_files_timeout",
        hint=(
            "Check that the host is reachable, the homelab-ops Unraid plugin is running and the "
            "HTTPS listener on port 8443 is open; a TLS trust problem shows up as a connection "
            "error when verification is on; see docs/setup/unraid.md."
        ),
    )


def _unavailable_error() -> AdapterError:
    return AdapterError(
        "The Unraid open-files helper could not be reached.",
        code="unraid_open_files_unavailable",
        hint=(
            "Check that the host is reachable, the homelab-ops Unraid plugin is running and the "
            "HTTPS listener on port 8443 is open. If the Unraid certificate is self-signed, trust "
            "it or leave Ignore TLS errors on (insecure); a TLS trust problem shows up as a "
            "connection error when verification is on; see docs/setup/unraid.md."
        ),
    )


def _tls_error() -> AdapterError:
    return AdapterError(
        "The Unraid open-files helper TLS certificate could not be verified.",
        code="open_files_tls",
        hint=_TLS_HINT,
    )


def _caused_by_tls(error: BaseException) -> bool:
    """True when a connection failure was caused by certificate/TLS trust."""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ssl.SSLError):
            return True
        lowered = str(current).lower()
        if any(marker in lowered for marker in (
            "certificate verify failed",
            "certificate is not trusted",
            "unknown ca",
            "hostname mismatch",
            "self-signed certificate",
        )):
            return True
        current = current.__cause__ or current.__context__
    return False


async def snapshot(config: dict[str, Any], ctx: Context) -> OpenFiles:
    """Read the current open-files snapshot for one Unraid connection.

    This is the single entry point the ``open_files`` widget calls. Config is
    validated before any request; the token travels only in the request
    header and is never logged.
    """
    try:
        settings = validate_config(config)
    except AdapterError:
        logger.warning("unraid open-files request failed: config_invalid")
        raise
    url = endpoint_url(settings)
    headers = request_headers(settings)
    try:
        response = await ctx.request(
            "GET", url, headers=headers, timeout=OPEN_FILES_TIMEOUT_SECONDS,
            verify=not config.get("insecure", True), auth_errors=False,
        )
    except AuthFailed as error:
        logger.warning("unraid open-files request failed: unauthorized")
        raise _unauthorized() from error
    except Unreachable as error:
        if isinstance(error.__cause__, (httpx.TimeoutException, TimeoutError)):
            logger.warning("unraid open-files request failed: timeout")
            raise _timeout_error() from error
        if _caused_by_tls(error):
            logger.warning("unraid open-files request failed: tls")
            raise _tls_error() from error
        logger.warning("unraid open-files request failed: unreachable")
        raise _unavailable_error() from error
    except (httpx.TimeoutException, TimeoutError) as error:
        logger.warning("unraid open-files request failed: timeout")
        raise _timeout_error() from error
    except httpx.HTTPError as error:
        if isinstance(error, httpx.TimeoutException):
            logger.warning("unraid open-files request failed: timeout")
            raise _timeout_error() from error
        if _caused_by_tls(error):
            logger.warning("unraid open-files request failed: tls")
            raise _tls_error() from error
        logger.warning("unraid open-files request failed: unreachable")
        raise _unavailable_error() from error

    status = response.status_code
    if status == 200:
        raw = response.content
        if len(raw) > MAX_OUTPUT_BYTES:
            logger.warning("unraid open-files request failed: output_too_large")
            raise _too_large(f"output exceeds {MAX_OUTPUT_BYTES} bytes.")
        try:
            return parse_output(response.text)
        except AdapterError as error:
            logger.warning("unraid open-files response failed: %s", error.code)
            raise
    if status in (401, 403):
        logger.warning("unraid open-files request failed: unauthorized")
        raise _unauthorized()
    if status == 404:
        logger.warning("unraid open-files request failed: plugin_missing")
        raise _plugin_missing()
    logger.warning("unraid open-files request failed: http_error")
    raise _http_error(status)
