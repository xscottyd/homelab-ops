"""Parser and validation for the Unraid bounded open-files helper output.

The host helper (``deploy/unraid/open-files-agent.py``) is the only thing
that reads ``/proc/<pid>/fd``. This module turns its bounded JSON document
into a typed :class:`OpenFiles` snapshot for the Unraid adapter and refuses
anything malformed instead of presenting a healthy empty list.

The later SSH transport slice should run the forced command with
:data:`SSH_TIMEOUT_SECONDS` and :data:`MAX_OUTPUT_BYTES` limits, then hand
``stdout``, ``stderr`` and the exit status to :func:`parse_command_result`.

Path-length policy: a path longer than :data:`MAX_PATH_LENGTH` characters is
**refused** with an :class:`AdapterError` rather than truncated, because a
truncated path would name a different file. Entry count is capped at
:data:`MAX_ENTRIES`; entries beyond the cap are dropped and ``truncated`` is
set to ``True``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ..adapters.base import AdapterError, Context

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


async def snapshot(config: dict[str, Any], ctx: Context) -> OpenFiles:
    """Read the current open-files snapshot for one Unraid connection.

    The forced-command SSH transport lands in a later slice. Until it is
    wired in this raises an actionable :class:`AdapterError` instead of
    pretending the host has no open files; the widget already calls here, so
    only this body changes when the transport arrives.
    """
    _ = (config, ctx)
    raise AdapterError(
        "The Unraid open-files helper transport is not configured yet.",
        code="unraid_open_files_unavailable",
        hint=(
            "Configure the restricted open-files helper connection on the Unraid integration; "
            "the card cannot read open files without it."
        ),
    )


def parse_command_result(
    stdout: Any,
    stderr: Any,
    returncode: int,
    *,
    max_bytes: int = MAX_OUTPUT_BYTES,
) -> OpenFiles:
    """Validate the result shape the later SSH transport will hand over.

    The transport owns spawning ssh and enforcing :data:`SSH_TIMEOUT_SECONDS`.
    It passes the raw ``stdout``/``stderr`` (bytes or str) and the exit status
    here; a non-zero exit or an empty answer with diagnostics is an
    :class:`AdapterError`, never an empty healthy list.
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
