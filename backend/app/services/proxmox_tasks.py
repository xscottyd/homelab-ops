"""Bounded polling of Proxmox VE tasks and their real exit status.

A Proxmox POST that changes infrastructure returns a UPID (a task handle), not
success. Success only exists once ``GET /nodes/{node}/tasks/{upid}/status``
answers ``status == "stopped"`` with an ``exitstatus`` beginning ``OK``.
``WARNINGS: n`` is finished with warnings, ``ERROR: ...`` is a failure, and a
deadline reached while the task still runs is an honest "still running"
result, never success. Nothing here retries the mutation itself.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from ..adapters.base import AdapterError, AuthFailed, Context, base_url

#: Never poll more often than this, and never wait longer than this.
MAX_TASK_POLLS = 10
MAX_TASK_DEADLINE_SECONDS = 60.0
DEFAULT_TASK_DEADLINE_SECONDS = 30.0
DEFAULT_TASK_INTERVAL_SECONDS = 2.0

#: The node name as it may appear in a path: one plain name, no traversal.
_NODE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
#: A UPID goes into a path too, and is a single safe segment without queries
#: or traversal. Real UPIDs carry colons, at signs and exclamation marks.
_UPID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@!+-]{0,299}$")

#: Where an adapter puts the remote handle on ``ctx.cache`` so the widgets
#: route can copy it onto the durable ActionJob after the adapter returns.
_REMOTE_TASK_PREFIX = "remote_task_id:"


@dataclass(frozen=True)
class TaskStatus:
    """One reading of a Proxmox task: what it is doing and how it ended."""

    status: str
    exitstatus: str
    ok: bool
    finished: bool

    @property
    def warnings(self) -> bool:
        """Finished, but with warnings rather than a clean OK."""
        return self.finished and not self.ok and self.exitstatus.upper().startswith("WARNINGS")


def plain_node(value: Any) -> str:
    """A node name safe to put in a path, or a ``bad_param`` refusal."""
    if not isinstance(value, str) or not value or ".." in value or not _NODE_NAME.fullmatch(value):
        raise AdapterError("The node name is not a plain node name.", code="bad_param")
    return value


def safe_upid(value: Any) -> str:
    """A UPID safe to put in a path, or a ``bad_param`` refusal."""
    if not isinstance(value, str):
        raise AdapterError("The task id is not a plain Proxmox UPID.", code="bad_param")
    text = value.strip()
    if not text or ".." in text or "/" in text or "?" in text or "#" in text or "%" in text or "\\" in text:
        raise AdapterError("The task id is not a plain Proxmox UPID.", code="bad_param")
    if not _UPID.fullmatch(text):
        raise AdapterError("The task id is not a plain Proxmox UPID.", code="bad_param")
    return text


def parse_task_status(payload: Any) -> TaskStatus:
    """Read a task status payload (full envelope or ``data``) into a TaskStatus.

    The documented shape is ``{"data": {"status": "running"|"stopped",
    "exitstatus": "OK" | "WARNINGS: n" | "ERROR: ...", "upid": ..., "node":
    ..., "type": ..., "pid": ...}}``. Nothing but a stopped task with an
    ``OK`` exit status is ``ok``.
    """
    data = payload
    if isinstance(payload, dict) and "data" in payload:
        data = payload.get("data")
    if not isinstance(data, dict):
        raise AdapterError("Proxmox answered with a task status this cannot read.", code="bad_response")
    status = str(data.get("status") or "").strip()
    exitstatus = str(data.get("exitstatus") or "").strip()
    finished = status == "stopped"
    ok = finished and exitstatus.startswith("OK")
    return TaskStatus(status=status or "unknown", exitstatus=exitstatus, ok=ok, finished=finished)


def task_cache_key(widget_id: int) -> str:
    """The key under which an adapter leaves a remote task id on ``ctx.cache``."""
    return f"{_REMOTE_TASK_PREFIX}{widget_id}"


def remember_remote_task(ctx: Context, upid: str) -> None:
    """Remember the UPID so the widgets route can store it on the ActionJob."""
    if ctx.widget_id is None:
        return
    ctx.cache[task_cache_key(ctx.widget_id)] = str(upid)


def _headers(config: dict[str, Any]) -> dict[str, str]:
    return {"Authorization": f"PVEAPIToken={config.get('token_id', '')}={config.get('token_secret', '')}"}


async def _fetch_task_status(ctx: Context, config: dict[str, Any], node: str, upid: str) -> Any:
    url = f"{base_url(config)}/api2/json/nodes/{node}/tasks/{upid}/status"
    try:
        payload = await ctx.get_json(
            url,
            headers=_headers(config),
            verify=not config.get("insecure", True),
            cache_seconds=0,
        )
    except AuthFailed as failure:
        raise AdapterError(
            f"Proxmox refused to read the task status with HTTP {failure.status or 403}. "
            "The API token may lack Sys.Audit on /nodes.",
            code="auth_failed",
            hint="With Privilege Separation on, grant Sys.Audit on /nodes to the token itself; see docs/setup/proxmox.md.",
        ) from failure
    return payload.get("data") if isinstance(payload, dict) else payload


async def wait_for_task(
    ctx: Context,
    config: dict[str, Any],
    node: str,
    upid: str,
    *,
    deadline_seconds: float = DEFAULT_TASK_DEADLINE_SECONDS,
    interval_seconds: float = DEFAULT_TASK_INTERVAL_SECONDS,
    fetch: Callable[[str, str], Awaitable[Any]] | None = None,
    sleep: Callable[[float], Awaitable[Any]] | None = None,
    clock: Callable[[], float] | None = None,
) -> TaskStatus:
    """Poll one Proxmox task at most ten times and no longer than sixty seconds.

    Returns the final ``TaskStatus`` for a stopped ``OK`` or ``WARNINGS`` task,
    or a not-ok, not-finished status when the deadline or the poll bound is
    reached (the task is still running). A stopped task with any other exit
    status raises :class:`AdapterError` with code ``task_failed``. The mutation
    that produced the UPID is never retried here.
    """
    node = plain_node(node)
    upid = safe_upid(upid)
    deadline = max(0.0, min(float(deadline_seconds), MAX_TASK_DEADLINE_SECONDS))
    interval = max(0.0, float(interval_seconds))
    fetcher = fetch or (lambda one_node, one_upid: _fetch_task_status(ctx, config, one_node, one_upid))
    sleeper = sleep or asyncio.sleep
    now = clock or time.monotonic
    start = now()
    polls = 0
    while polls < MAX_TASK_POLLS:
        if polls > 0 and now() - start >= deadline:
            break
        polls += 1
        payload = await fetcher(node, upid)
        outcome = parse_task_status(payload)
        if outcome.finished:
            if outcome.ok or outcome.warnings:
                return outcome
            raise AdapterError(
                f"Proxmox task failed: {outcome.exitstatus or 'unknown exit status'} (UPID {upid}).",
                code="task_failed",
                hint="Read the task log in Proxmox; the action was not retried.",
            )
        remaining = deadline - (now() - start)
        if remaining <= 0 or polls >= MAX_TASK_POLLS:
            break
        await sleeper(min(interval, remaining) if interval > 0 else 0)
    return TaskStatus(status="running", exitstatus="", ok=False, finished=False)
