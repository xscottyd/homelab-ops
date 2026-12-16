"""Parser, validation and SSH transport for the Unraid bounded open-files helper.

The host helper (``deploy/unraid/open-files-agent.py``) is the only thing
that reads ``/proc/<pid>/fd``. This module turns its bounded JSON document
into a typed :class:`OpenFiles` snapshot for the Unraid adapter and refuses
anything malformed instead of presenting a healthy empty list.

The transport runs the helper through SSH with a fixed argument array and a
dedicated key whose ``authorized_keys`` entry forces
``/usr/local/bin/homelab-ops-open-files``. No shell is involved and no widget
input reaches the command line. The config inputs are validated first; the
timeout is bounded by :data:`SSH_TIMEOUT_SECONDS` and output by
:data:`MAX_OUTPUT_BYTES` before ``stdout``, ``stderr`` and the exit status are
handed to :func:`parse_command_result`.

Path-length policy: a path longer than :data:`MAX_PATH_LENGTH` characters is
**refused** with an :class:`AdapterError` rather than truncated, because a
truncated path would name a different file. Entry count is capped at
:data:`MAX_ENTRIES`; entries beyond the cap are dropped and ``truncated`` is
set to ``True``.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from ..adapters.base import AdapterError, Context

logger = logging.getLogger(__name__)

#: Hard cap on entries returned to the widget.
MAX_ENTRIES = 200
#: A path longer than this is refused (never truncated).
MAX_PATH_LENGTH = 4096
#: Bound for process, user, mode and share strings.
MAX_TEXT_LENGTH = 256
#: Bound for the helper's whole stdout document.
MAX_OUTPUT_BYTES = 1024 * 1024
#: Poll/transport timeout the SSH slice must use.
SSH_TIMEOUT_SECONDS = 10.0
#: Only paths under this root are ever accepted.
USER_ROOT = "/mnt/user/"

#: The SSH client binary installed in the app image.
SSH_BINARY = "ssh"
#: Remote command requested of the forced-command account.
FORCED_COMMAND = "/usr/local/bin/homelab-ops-open-files"
#: Connection timeout handed to ssh itself.
SSH_CONNECT_TIMEOUT_SECONDS = 5
#: Read granularity while capping stdout/stderr.
_READ_CHUNK_BYTES = 65536
#: Seconds to wait for a killed process to be reaped.
_KILL_WAIT_SECONDS = 1.0

_USER_RE = re.compile(r"^[a-zA-Z0-9._-]+$")
_HOST_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9])?$")
_OPENSSH_KEY_PREFIXES = ("ssh-", "ecdsa-", "sk-ssh-", "sk-ecdsa-")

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


def _command_failed(detail: str, *, hint: str = "") -> AdapterError:
    return AdapterError(
        f"The Unraid open-files helper failed: {detail}",
        code="unraid_open_files_command_failed",
        hint=hint or "Check that the helper is installed and the forced SSH command works.",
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


def _to_text(value: Any, what: str, max_bytes: int) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        if len(value) > max_bytes:
            raise _too_large(f"{what} exceeds {max_bytes} bytes.")
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError as error:
            raise _invalid(f"{what} is not valid UTF-8.") from error
    if isinstance(value, str):
        if len(value.encode("utf-8", errors="replace")) > max_bytes:
            raise _too_large(f"{what} exceeds {max_bytes} bytes.")
        return value
    raise _invalid(f"{what} must be text or bytes.")


def _bounded_stderr(text: str) -> str:
    cleaned = " ".join(text.split())
    return cleaned[:300]


@dataclass(frozen=True)
class SshConfig:
    """Validated values needed for one forced-command SSH call."""

    host: str
    user: str
    port: int
    private_key: str
    host_key: str


def _config_invalid(detail: str, *, hint: str = "") -> AdapterError:
    return AdapterError(
        f"The open-files SSH connection is not configured correctly: {detail}",
        code="unraid_open_files_config_invalid",
        hint=hint
        or "Check the SSH host, user, port, private key and host key of the Unraid integration; see docs/setup/unraid.md.",
    )


def _host_from_url(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    text = value.strip()
    try:
        parsed = urlsplit(text if "://" in text else f"//{text}")
    except ValueError:
        return ""
    return parsed.hostname or ""


def _validated_host(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise _config_invalid("the SSH host is missing. Set SSH host or a URL with a host.")
    host = value
    if any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in host):
        raise _config_invalid("the SSH host must not contain whitespace or control characters.")
    if host.startswith("-"):
        raise _config_invalid("the SSH host must not start with '-'.")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if ":" in host:
        try:
            parsed = ipaddress.ip_address(host)
        except ValueError as error:
            raise _config_invalid("the SSH host must be a plain hostname or IP address, not host:port.") from error
        if not isinstance(parsed, ipaddress.IPv6Address):
            raise _config_invalid("the SSH host must be a plain hostname or IP address.")
        return str(parsed)
    if len(host) > 253 or host.startswith(".") or ".." in host or "@" in host or "/" in host:
        raise _config_invalid("the SSH host must be a plain hostname or IP address.")
    if any(not _HOST_LABEL_RE.match(label) for label in host.split(".")):
        raise _config_invalid("the SSH host must be a plain hostname or IP address without shell characters.")
    return host


def _validated_user(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise _config_invalid("the SSH user is missing.")
    if value.startswith("-") or not _USER_RE.match(value):
        raise _config_invalid("the SSH user may only contain letters, digits, '.', '_' and '-'.")
    return value


def _validated_port(value: Any) -> int:
    if value in (None, ""):
        return 22
    if isinstance(value, bool):
        raise _config_invalid("the SSH port must be a whole number from 1 to 65535.")
    port: int
    if isinstance(value, int):
        port = value
    elif isinstance(value, float):
        if not value.is_integer():
            raise _config_invalid("the SSH port must be a whole number from 1 to 65535.")
        port = int(value)
    elif isinstance(value, str) and value.strip().isdigit():
        port = int(value.strip())
    else:
        raise _config_invalid("the SSH port must be a whole number from 1 to 65535.")
    if not 1 <= port <= 65535:
        raise _config_invalid("the SSH port must be a whole number from 1 to 65535.")
    return port


def _validated_secret(config: dict[str, Any], name: str, what: str) -> str:
    value = config.get(name)
    if not isinstance(value, str) or not value.strip():
        raise _config_invalid(f"{what} is missing.")
    if "\x00" in value:
        raise _config_invalid(f"{what} contains a NUL character.")
    return value


def _known_hosts_line(value: Any, host: str, port: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _config_invalid("the SSH host key is missing.")
    line = value.strip()
    if any(character in "\r\n" or ord(character) < 32 or ord(character) == 127 for character in line):
        raise _config_invalid("the SSH host key must be one known_hosts line with no line breaks.")
    tokens = line.split()
    if tokens and tokens[0].startswith(_OPENSSH_KEY_PREFIXES):
        pattern = f"[{host}]:{port}" if port != 22 else host
        line = f"{pattern} {line}"
        tokens = line.split()
    if len(tokens) < 3 or not tokens[1].startswith(_OPENSSH_KEY_PREFIXES):
        raise _config_invalid(
            "the SSH host key must be one known_hosts line (host, key type and key) or a bare public key line."
        )
    return line


def validate_config(config: dict[str, Any]) -> SshConfig:
    """Validate the transport fields before anything is spawned.

    Refuses missing, malformed or option-like values so no config text can
    become an extra ssh option, a shell fragment or a second destination.
    """
    if not isinstance(config, dict):
        raise _config_invalid("the connection has no configuration to read.")
    explicit_host = config.get("ssh_host")
    if explicit_host not in (None, ""):
        host = _validated_host(explicit_host)
    else:
        url_host = _host_from_url(config.get("url"))
        if not url_host:
            raise _config_invalid("the SSH host is missing. Set SSH host or a URL with a host.")
        host = _validated_host(url_host)
    user = _validated_user(config.get("ssh_user"))
    port = _validated_port(config.get("ssh_port"))
    private_key = _validated_secret(config, "ssh_private_key", "the SSH private key")
    host_key = _known_hosts_line(config.get("ssh_host_key"), host, port)
    return SshConfig(host=host, user=user, port=port, private_key=private_key, host_key=host_key)


def build_ssh_argv(settings: SshConfig, *, key_path: str, known_hosts_path: str) -> list[str]:
    """The fixed ssh argument array for one open-files call.

    Every element is a constant, a path we created or a value validated by
    :func:`validate_config`. No shell is used and no caller-supplied extra
    argument can enter this list.
    """
    return [
        SSH_BINARY,
        "-o", "BatchMode=yes",
        "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", f"ConnectTimeout={SSH_CONNECT_TIMEOUT_SECONDS}",
        "-i", key_path,
        "-o", f"UserKnownHostsFile={known_hosts_path}",
        "-o", "GlobalKnownHostsFile=/dev/null",
        "-o", "PreferredAuthentications=publickey",
        "-o", "PasswordAuthentication=no",
        "-o", "KbdInteractiveAuthentication=no",
        "-T",
        "-p", str(settings.port),
        f"{settings.user}@{settings.host}",
        FORCED_COMMAND,
    ]


def build_ssh_command(config: dict[str, Any], *, key_path: str, known_hosts_path: str) -> list[str]:
    """Validate the config and return the argument array without spawning anything."""
    return build_ssh_argv(validate_config(config), key_path=key_path, known_hosts_path=known_hosts_path)


def _write_secret_file(content: str, paths: list[str]) -> str:
    fd, path = tempfile.mkstemp(prefix="unraid-open-files-", suffix=".tmp")
    paths.append(path)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    return path


async def _spawn(argv: list[str]) -> Any:
    try:
        return await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except (OSError, NotImplementedError) as error:
        logger.warning("unraid open-files transport failed: spawn_failed")
        raise AdapterError(
            "The SSH client for the open-files helper could not be started.",
            code="unraid_open_files_unavailable",
            hint="Check that openssh-client is installed in the app image and that temporary key files can be created.",
        ) from error


def _kill(process: Any) -> None:
    if getattr(process, "returncode", None) is not None:
        return
    try:
        process.kill()
    except ProcessLookupError:
        pass


async def _kill_process(process: Any) -> None:
    _kill(process)
    wait = getattr(process, "wait", None)
    if wait is None:
        return
    try:
        await asyncio.wait_for(wait(), _KILL_WAIT_SECONDS)
    except (TimeoutError, ProcessLookupError):
        pass


async def _read_bounded(process: Any, stream: Any) -> tuple[bytes, bool]:
    if stream is None:
        return b"", False
    chunks = bytearray()
    while True:
        chunk = await stream.read(_READ_CHUNK_BYTES)
        if not chunk:
            return bytes(chunks), False
        chunks.extend(chunk)
        if len(chunks) > MAX_OUTPUT_BYTES:
            _kill(process)
            return bytes(chunks), True


async def _collect(process: Any) -> tuple[bytes, bytes, bool]:
    out_task = asyncio.create_task(_read_bounded(process, getattr(process, "stdout", None)))
    err_task = asyncio.create_task(_read_bounded(process, getattr(process, "stderr", None)))
    try:
        (stdout, out_over), (stderr, err_over) = await asyncio.gather(out_task, err_task)
    except BaseException:
        out_task.cancel()
        err_task.cancel()
        raise
    return stdout, stderr, out_over or err_over


async def _run_ssh(argv: list[str]) -> tuple[bytes, bytes, int, bool]:
    process = await _spawn(argv)

    async def finish() -> tuple[bytes, bytes, int, bool]:
        stdout, stderr, overflow = await _collect(process)
        code = await process.wait()
        if code is None:
            code = process.returncode
        if not isinstance(code, int):
            code = 1
        return stdout, stderr, code, overflow

    try:
        return await asyncio.wait_for(finish(), SSH_TIMEOUT_SECONDS)
    except TimeoutError:
        await _kill_process(process)
        logger.warning("unraid open-files transport failed: timeout")
        raise AdapterError(
            f"The Unraid open-files helper did not answer within {SSH_TIMEOUT_SECONDS:g} seconds.",
            code="unraid_open_files_timeout",
            hint=(
                "Check that the host is reachable, the forced SSH command is installed and the key is "
                "accepted; see docs/setup/unraid.md."
            ),
        ) from None
    except OSError as error:
        await _kill_process(process)
        logger.warning("unraid open-files transport failed: io_error")
        raise AdapterError(
            "The SSH client for the open-files helper stopped unexpectedly.",
            code="unraid_open_files_unavailable",
            hint="Check that the host is reachable and the forced SSH command is installed; see docs/setup/unraid.md.",
        ) from error


async def snapshot(config: dict[str, Any], ctx: Context) -> OpenFiles:
    """Read the current open-files snapshot for one Unraid connection.

    This is the single entry point the ``open_files`` widget calls. Config is
    validated before anything spawns; the private key and the expected host
    key live only in short-lived 0600 files removed in ``finally``.
    """
    _ = ctx
    try:
        settings = validate_config(config)
    except AdapterError:
        logger.warning("unraid open-files transport failed: config_invalid")
        raise
    paths: list[str] = []
    try:
        try:
            key_path = _write_secret_file(settings.private_key, paths)
            known_hosts_path = _write_secret_file(settings.host_key + "\n", paths)
        except OSError as error:
            logger.warning("unraid open-files transport failed: temp_file_error")
            raise AdapterError(
                "The open-files helper key files could not be prepared.",
                code="unraid_open_files_unavailable",
                hint="Check that the app's temporary directory is writable; see docs/setup/unraid.md.",
            ) from error
        argv = build_ssh_argv(settings, key_path=key_path, known_hosts_path=known_hosts_path)
        stdout, stderr, returncode, overflow = await _run_ssh(argv)
        if overflow:
            logger.warning("unraid open-files transport failed: output_too_large")
            raise _too_large(f"output exceeds {MAX_OUTPUT_BYTES} bytes.")
        try:
            return parse_command_result(stdout, stderr, returncode)
        except AdapterError as error:
            logger.warning("unraid open-files helper failed: %s", error.code)
            raise
    finally:
        for path in paths:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass


def parse_command_result(
    stdout: Any,
    stderr: Any,
    returncode: int,
    *,
    max_bytes: int = MAX_OUTPUT_BYTES,
) -> OpenFiles:
    """Validate the result shape the SSH transport hands over.

    The transport owns spawning ssh and enforcing :data:`SSH_TIMEOUT_SECONDS`
    and :data:`MAX_OUTPUT_BYTES`. It passes the raw ``stdout``/``stderr``
    (bytes or str) and the exit status here; a non-zero exit or an empty
    answer with diagnostics is an :class:`AdapterError`, never an empty
    healthy list.
    """
    out_text = _to_text(stdout, "stdout", max_bytes)
    err_text = _to_text(stderr, "stderr", max_bytes)
    if returncode != 0:
        detail = _bounded_stderr(err_text) or f"exit status {returncode}"
        lower = detail.lower()
        if "permission denied" in lower:
            hint = (
                "The restricted Unraid account cannot read /proc; run the helper as an account "
                "permitted to read /proc/<pid>/fd, still restricted to the forced command."
            )
        else:
            hint = "Check that the forced SSH command is installed and runnable on the Unraid host."
        raise _command_failed(f"exit status {returncode}: {detail}", hint=hint)
    if not out_text.strip():
        detail = _bounded_stderr(err_text)
        if detail:
            raise _command_failed(f"the helper returned no JSON ({detail})")
        raise _invalid("the helper returned no output.")
    return parse_output(out_text)
