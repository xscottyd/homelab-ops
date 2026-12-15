#!/usr/bin/env python3
"""Bounded read-only open-file inventory for an Unraid host.

This script is installed as an SSH forced command. It lists
``/proc/<pid>/fd`` symlinks, optionally asks ``smbstatus`` for SMB user and
lock metadata, and prints one bounded JSON document. It never walks
``/mnt/user``, never opens file contents, never runs ``du`` and ignores its
own command-line arguments.

The pure helpers below are importable without touching a real ``/proc`` so
the parser and the mapping logic can be unit-tested from synthetic data.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from typing import Any

MAX_FILES = 200
MAX_PATH_LENGTH = 4096
MAX_TEXT_LENGTH = 256
MAX_SMBSTATUS_CHARS = 1_000_000
SMBSTATUS_TIMEOUT_SECONDS = 2.0
USER_ROOT = "/mnt/user/"


def utc_now() -> str:
    """Current UTC time in the contract's ``YYYY-MM-DDTHH:MM:SSZ`` shape."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _clean_text(value: Any, limit: int = MAX_TEXT_LENGTH) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if len(text) > limit:
        text = text[:limit]
    return "".join(ch for ch in text if ord(ch) >= 32 and ord(ch) != 127) or None


def is_reportable_path(path: Any) -> bool:
    """True only for a sane path below ``/mnt/user/``.

    Sockets, pipes, devices, deleted files and paths outside the array are
    skipped. A share name is required, but the path may name the share
    directory itself (its ``share`` field is then ``None``).
    """
    if not isinstance(path, str) or not path.startswith(USER_ROOT):
        return False
    if len(path) > MAX_PATH_LENGTH:
        return False
    if path.endswith(" (deleted)"):
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        return False
    rest = path[len(USER_ROOT):]
    if not rest:
        return False
    components = rest.split("/")
    return all(part not in ("", ".", "..") for part in components)


def share_of(path: Any) -> str | None:
    """The share from an ``/mnt/user/<share>/...`` prefix, or ``None``."""
    if not is_reportable_path(path):
        return None
    rest = path[len(USER_ROOT):]
    share, slash, tail = rest.partition("/")
    if not slash or not tail:
        return None
    if not share or share in (".", "..") or not _clean_text(share):
        return None
    return share


def _lookup(mapping: dict[Any, Any] | None, pid: int) -> Any:
    if not mapping:
        return None
    if pid in mapping:
        return mapping[pid]
    return mapping.get(str(pid))


def collect_entries(
    records: Iterable[dict[str, Any]],
    *,
    users: dict[Any, Any] | None = None,
    modes: dict[Any, Any] | None = None,
    limit: int = MAX_FILES,
) -> tuple[list[dict[str, Any]], bool]:
    """Turn raw scan records into contract entries, sorted and capped.

    Returns ``(files, truncated)``. ``truncated`` is true only when at least
    one reportable entry had to be dropped by the cap.
    """
    entries: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        pid_raw = record.get("pid")
        if isinstance(pid_raw, bool) or not isinstance(pid_raw, int) or pid_raw <= 0:
            continue
        path = record.get("path")
        if not is_reportable_path(path):
            continue
        process = _clean_text(record.get("process"))
        user = _clean_text(_lookup(users, pid_raw))
        mode = _clean_text(_lookup(modes, pid_raw))
        entries.append({
            "pid": pid_raw,
            "process": process,
            "user": user,
            "mode": mode,
            "path": path,
            "share": share_of(path),
        })
    entries.sort(key=lambda item: (item["path"], item["pid"], item["process"] or ""))
    if limit is None or limit < 0:
        return entries, False
    truncated = len(entries) > limit
    if truncated:
        entries = entries[:limit]
    return entries, truncated


def build_report(
    records: Iterable[dict[str, Any]],
    *,
    users: dict[Any, Any] | None = None,
    modes: dict[Any, Any] | None = None,
    limit: int = MAX_FILES,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Assemble the exact output document from raw scan records."""
    files, truncated = collect_entries(records, users=users, modes=modes, limit=limit)
    return {
        "generated_at": generated_at or utc_now(),
        "truncated": truncated,
        "files": files,
    }


def render_json(payload: dict[str, Any]) -> str:
    """One deterministic, compact JSON line."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"


def parse_smbstatus_brief(text: str) -> dict[int, str]:
    """``smbstatus -b`` brief table mapped from PID to username."""
    users: dict[int, str] = {}
    if not isinstance(text, str):
        return users
    for line in text[:MAX_SMBSTATUS_CHARS].splitlines():
        parts = line.split()
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        pid = int(parts[0])
        user = _clean_text(parts[1])
        if pid > 0 and user and user != "-":
            users[pid] = user
    return users


def parse_smbstatus_locks(text: str) -> dict[int, str]:
    """``smbstatus -L`` locked-files table mapped from PID to a short mode."""
    modes: dict[int, str] = {}
    if not isinstance(text, str):
        return modes
    mapping = {"RDONLY": "r", "WRONLY": "w", "RDWR": "rw"}
    for line in text[:MAX_SMBSTATUS_CHARS].splitlines():
        parts = line.split()
        if not parts or not parts[0].isdigit():
            continue
        pid = int(parts[0])
        if pid <= 0:
            continue
        for token in parts[1:8]:
            mode = mapping.get(token.strip("-").upper())
            if mode:
                modes[pid] = mode
                break
    return modes


def _smbstatus_table(
    runner: Callable[..., Any],
    args: list[str],
    parser: Callable[[str], dict[int, Any]],
) -> dict[int, Any]:
    try:
        result = runner(
            args,
            capture_output=True,
            text=True,
            timeout=SMBSTATUS_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}
    if getattr(result, "returncode", 1) != 0:
        return {}
    stdout = getattr(result, "stdout", "") or ""
    if not isinstance(stdout, str):
        return {}
    try:
        return parser(stdout)
    except (TypeError, ValueError, UnicodeError):
        return {}


def read_smbstatus(
    runner: Callable[..., Any] | None = None,
) -> tuple[dict[int, str], dict[int, str]]:
    """Best-effort ``smbstatus`` metadata; any absence simply yields ``{}``."""
    run = runner or subprocess.run
    users = _smbstatus_table(run, ["smbstatus", "-b"], parse_smbstatus_brief)
    modes = _smbstatus_table(run, ["smbstatus", "-L"], parse_smbstatus_locks)
    return users, modes


def _process_name(proc_root: str, pid_dir: str) -> str | None:
    comm_path = os.path.join(proc_root, pid_dir, "comm")
    try:
        with open(comm_path, encoding="utf-8", errors="replace") as handle:
            return _clean_text(handle.read(MAX_TEXT_LENGTH * 4))
    except OSError:
        return None


def scan_proc_paths(
    proc_root: str = "/proc",
    *,
    readlink: Callable[[str], str] = os.readlink,
    listdir: Callable[[str], list[str]] = os.listdir,
) -> list[dict[str, Any]]:
    """Enumerate ``/proc/<pid>/fd`` symlinks only.

    Vanished PIDs, vanished descriptors and per-descriptor permission races
    are ignored. A failure to list ``proc_root`` itself propagates so the
    caller can report a real permission error instead of a healthy empty
    list.
    """
    records: list[dict[str, Any]] = []
    names = listdir(proc_root)
    for name in sorted(str(entry) for entry in names):
        if not name.isdigit():
            continue
        pid = int(name)
        fd_dir = os.path.join(proc_root, name, "fd")
        try:
            fds = listdir(fd_dir)
        except OSError:
            continue
        process = _process_name(proc_root, name)
        for fd in sorted(str(entry) for entry in fds):
            fd_path = os.path.join(fd_dir, fd)
            try:
                target = readlink(fd_path)
            except OSError:
                continue
            if not is_reportable_path(target):
                continue
            records.append({"pid": pid, "process": process, "path": target})
    return records


def _bounded_error(error: BaseException) -> str:
    if isinstance(error, PermissionError):
        return "open-files-agent: permission denied reading /proc\n"
    name = error.__class__.__name__
    detail = " ".join(str(error).split())[:200]
    suffix = f": {detail}" if detail else ""
    return f"open-files-agent: cannot read /proc ({name}{suffix})\n"


def main(argv: list[str] | None = None) -> int:
    """Run the helper. Arguments are deliberately ignored."""
    del argv
    try:
        records = scan_proc_paths()
    except OSError as error:
        sys.stderr.write(_bounded_error(error))
        return 1
    users, modes = read_smbstatus()
    payload = build_report(records, users=users, modes=modes)
    sys.stdout.write(render_json(payload))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
