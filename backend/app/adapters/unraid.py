"""Unraid through its GraphQL API (Unraid 7 with the API plugin or built-in).

⚠️ **One part at a time.** The five parts the cards read, ``info``,
``metrics``, ``array``, ``docker`` and ``vms``, are all declared non-null on
Unraid's ``Query`` type. GraphQL answers an error in a non-null field by
nulling its parent, and at the top that is the whole answer: ``data: null``.
So when a single part failed, a switched-off VM service or a key that may not
read Docker, every card of the connection showed the same error, including
the ones that never needed that part (issue #3 is a candidate). Each part is
now its own request, the cards ask only for what they show, and a part that
fails leaves a question mark where it belonged instead of taking the rest
along.

**VM schema compatibility.** Unraid 7.3's schema exposes
``vms { domains { id name state } }``, while 7.2 exposes
``vms { domain { name state } }``. The adapter asks with the approved 7.3
query first. Only when GraphQL rejects it as a schema/validation error naming
``domains`` as an unknown field does it fall back once to the legacy 7.2
query; the shape that answered is remembered in the integration cache so later
refreshes do not retry the wrong query. Any other GraphQL error still surfaces
as ``AdapterError`` (code ``graphql_error``) with the upstream message rather
than as an empty VM list.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import Any

from ..services import unraid_open_files
from . import demo as fake
from .base import (
    Adapter,
    AdapterError,
    Context,
    Field,
    WidgetData,
    WidgetType,
    base_url,
    percent,
    status_from_percent,
    worst,
)

#: Which VM query shape answered last, remembered per integration in ``ctx.cache``.
VMS_SHAPE_KEY = "unraid:vms_shape"

#: How many open-file rows a card displays at once (the service still caps at 200).
OPEN_FILES_DISPLAY_LIMIT = 50
#: A snapshot older than this is shown as stale rather than current.
OPEN_FILES_STALE_SECONDS = 180.0

#: Unraid 7.3 exposes ``domains`` (with stable ids); 7.2 exposes ``domain``.
VMS_QUERIES = {
    "domains": "{ vms { domains { id name state } } }",
    "domain": "{ vms { domain { name state } } }",
}

#: One query per top-level part, so that one refusal cannot null the others.
PARTS = {
    "info": "{ info { os { uptime } cpu { brand } } }",
    "metrics": "{ metrics { cpu { percentTotal } memory { percentTotal used total } } }",
    "array": "{ array { state capacity { kilobytes { used total free } } parities { name status temp } disks { name status temp fsSize fsUsed } } }",
    "docker": "{ docker { containers { names state } } }",
    "vms": VMS_QUERIES["domains"],
}

#: Wording GraphQL servers use when a field is absent from the schema.
_SCHEMA_ERROR_MARKERS = (
    "cannot query field",
    "unknown field",
    "undefined field",
    "does not exist",
    "not defined",
    "no field",
    "validation",
)


def is_unknown_domains_field(errors: Any) -> bool:
    """Whether GraphQL rejected the 7.3 ``domains`` field as unknown (a 7.2 schema).

    Only a schema/validation error naming ``domains`` may trigger the legacy
    fallback. Permission refusals and switched-off services must surface as-is.
    """
    if not isinstance(errors, list):
        return False
    for error in errors:
        if not isinstance(error, dict):
            continue
        message = str(error.get("message") or "")
        lowered = message.lower()
        extensions = error.get("extensions")
        code = str(extensions.get("code") or "").upper() if isinstance(extensions, dict) else ""
        looks_like_schema = code in {"GRAPHQL_VALIDATION_FAILED", "VALIDATION_FAILED"} or any(
            marker in lowered for marker in _SCHEMA_ERROR_MARKERS
        )
        if "domains" in lowered and looks_like_schema:
            return True
    return False


#: What each card reads; the first part is the one it cannot do without.
NEEDS = {
    "system": ("metrics", "array", "info"),
    "array": ("array",),
    "guests": ("docker", "vms"),
}


class UnraidAdapter(Adapter):
    kind = "unraid"
    label = "Unraid"
    category = "nas"
    description = "Array, disks, CPU, memory, containers and VMs through the GraphQL API."
    icon = "unraid"
    docs_url = "https://docs.unraid.net/API/"
    fields = (
        Field("url", "URL", type="url", required=True, placeholder="https://tower.local"),
        Field("api_key", "API key", type="password", secret=True, required=True, help="Settings > Management Access > API Keys"),
        Field("insecure", "Ignore TLS errors", type="bool", default=True),
        Field("ssh_host", "SSH host", help="The Unraid host to reach for open files. Defaults to the host in the URL."),
        Field("ssh_user", "SSH user", help="The restricted account whose authorized_keys forces the open-files helper; it never gets a shell."),
        Field("ssh_port", "SSH port", type="number", default=22, help="SSH port of the Unraid host. 22 unless changed."),
        Field("ssh_private_key", "SSH private key", type="password", secret=True, help="PEM private key of the dedicated key allowed in authorized_keys. Stored encrypted and never shown."),
        Field("ssh_host_key", "SSH host key", type="password", secret=True, help="One verified known_hosts line for this host, as printed by ssh-keyscan. Stored encrypted and never shown."),
    )
    widgets = (
        WidgetType(kind="system", label="System", description="CPU, memory, array usage and uptime.", renderer="stats", default_size=(4, 2), refresh_seconds=20, metrics=("cpu", "memory")),
        WidgetType(kind="array", label="Array disks", description="Every array disk with usage, temperature and status.", renderer="list", default_size=(3, 3), refresh_seconds=120),
        WidgetType(kind="guests", label="Containers and VMs", description="Running and stopped containers and VMs.", renderer="value", default_size=(2, 2), min_size=(1, 1), refresh_seconds=30, metrics=("running",)),
        WidgetType(kind="open_files", label="Open files", description="Open files under /mnt/user on the Unraid host; owner/admin only, never on a shared or kiosk board.", renderer="list", default_size=(4, 3), min_size=(2, 2), refresh_seconds=60),
    )

    async def _graphql(self, config: dict[str, Any], ctx: Context, query: str) -> dict[str, Any]:
        response = await ctx.request(
            "POST", f"{base_url(config)}/graphql", json_body={"query": query},
            headers={"x-api-key": str(config.get("api_key") or ""), "Content-Type": "application/json"},
            verify=not config.get("insecure", True),
        )
        if response.status_code >= 400:
            raise AdapterError(f"Unraid answered with HTTP {response.status_code}.", code="http_error")
        return response.json()

    @staticmethod
    def _refusal(part: str, errors: Any) -> AdapterError:
        first = errors[0] if isinstance(errors, list) and errors else {}
        message = first.get("message") if isinstance(first, dict) else None
        return AdapterError(
            f"Unraid refused the {part} part: {message or 'no data'}", code="graphql_error",
            hint="The API key may lack read permission for it, or the service behind it is switched off.",
        )

    async def _vms_part(self, config: dict[str, Any], ctx: Context) -> Any:
        """Read VMs with the 7.3 query, falling back once to 7.2 on schema drift."""
        preferred = ctx.cache.get(VMS_SHAPE_KEY)
        shapes = ("domain", "domains") if preferred == "domain" else ("domains", "domain")
        first_error: AdapterError | None = None
        for shape in shapes:
            payload = await self._graphql(config, ctx, VMS_QUERIES[shape])
            value = (payload.get("data") or {}).get("vms")
            if value is not None:
                ctx.cache[VMS_SHAPE_KEY] = shape
                return value
            errors = payload.get("errors")
            error = self._refusal("vms", errors)
            if shape == "domains" and is_unknown_domains_field(errors):
                first_error = error
                continue
            raise error
        raise first_error or self._refusal("vms", None)

    async def _part(self, config: dict[str, Any], ctx: Context, part: str, cache: float) -> Any:
        """One part of the answer, or the AdapterError that explains why not."""
        key = f"unraid:{part}"
        hit = ctx.cache.get(key)
        if cache and hit and hit[0] > time.monotonic():
            return hit[1]
        if part == "vms":
            value = await self._vms_part(config, ctx)
        else:
            payload = await self._graphql(config, ctx, PARTS[part])
            value = (payload.get("data") or {}).get(part)
            if value is None:
                raise self._refusal(part, payload.get("errors"))
        ctx.cache[key] = (time.monotonic() + cache, value)
        return value

    async def _parts(self, config: dict[str, Any], ctx: Context, parts: tuple[str, ...], cache: float = 5) -> dict[str, Any]:
        """Each part asked for, as its value or as the error it failed with."""
        answers = await asyncio.gather(*(self._part(config, ctx, part, cache) for part in parts), return_exceptions=True)
        found: dict[str, Any] = {}
        for part, answer in zip(parts, answers, strict=True):
            # Anything but a readable refusal (a cancelled task, a bug) is not ours to hide.
            if isinstance(answer, BaseException) and not isinstance(answer, AdapterError):
                raise answer
            found[part] = answer
        return found

    async def test(self, config: dict[str, Any], ctx: Context) -> str:
        found = await self._parts(config, ctx, tuple(PARTS), cache=0)
        failed = [part for part, value in found.items() if isinstance(value, AdapterError)]
        if len(failed) == len(found):
            raise found[failed[0]]
        array = found["array"] if not isinstance(found["array"], AdapterError) else {}
        text = f"Unraid answers, array is {array.get('state') or '?'}."
        if failed:
            text += " Not readable: " + "; ".join(found[part].message for part in failed)
        return text

    async def fetch(self, widget_kind: str, config: dict[str, Any], options: dict[str, Any], ctx: Context) -> WidgetData:
        if widget_kind == "open_files":
            snapshot = await unraid_open_files.snapshot(config, ctx)
            shown = snapshot.files[:OPEN_FILES_DISPLAY_LIMIT]
            items = []
            for one in shown:
                subtitle = " · ".join(part for part in (one.process, one.user, one.mode) if part)
                items.append({
                    "title": one.path,
                    "subtitle": subtitle,
                    "status": "warn" if "w" in (one.mode or "").lower() else "ok",
                })
            age = (datetime.now(UTC) - snapshot.generated_at).total_seconds()
            stale = age > OPEN_FILES_STALE_SECONDS
            truncated = snapshot.truncated or snapshot.count > len(shown)
            return WidgetData(
                status="warn" if stale or truncated else "ok",
                items=items,
                meta={
                    "total": snapshot.count,
                    "shown": len(items),
                    "truncated": truncated,
                    "stale": stale,
                    "generated_at": snapshot.generated_at.isoformat(),
                },
            )
        needs = NEEDS.get(widget_kind, NEEDS["guests"])
        found = await self._parts(config, ctx, needs)
        # Without its first part a card has nothing to show; the others may be missing.
        if isinstance(found[needs[0]], AdapterError):
            raise found[needs[0]]

        def part(name: str) -> dict[str, Any] | None:
            value = found.get(name)
            return None if isinstance(value, AdapterError) else (value or {})

        if widget_kind == "system":
            metrics = part("metrics") or {}
            array = part("array")
            info = part("info")
            cpu = round(float((metrics.get("cpu") or {}).get("percentTotal") or 0), 1)
            memory = round(float((metrics.get("memory") or {}).get("percentTotal") or 0), 1)
            used = None
            if array is not None:
                kb = (array.get("capacity") or {}).get("kilobytes") or {}
                used = percent(float(kb.get("used") or 0), float(kb.get("total") or 0))
            uptime = ((info or {}).get("os") or {}).get("uptime") or ""
            stopped = array is not None and array.get("state") not in ("STARTED", "started", None)
            return WidgetData(
                status="bad" if stopped else status_from_percent(worst(cpu, memory, used)),
                primary={"label": "CPU", "value": cpu, "unit": "%"},
                secondary=[
                    {"label": "Memory", "value": memory, "unit": "%", "metric": "memory"},
                    {"label": "Array", "value": used, "unit": "%"} if used is not None else {"label": "Array", "value": "?"},
                    {"label": "Since", "value": str(uptime)[:10] if info is not None else "?"},
                ],
                metrics={"cpu": cpu, "memory": memory},
            )
        if widget_kind == "array":
            array = part("array") or {}
            items = []
            for disk in list(array.get("parities") or []) + list(array.get("disks") or []):
                used = percent(float(disk.get("fsUsed") or 0), float(disk.get("fsSize") or 0)) if disk.get("fsSize") else None
                item = {"title": disk.get("name", "?"), "subtitle": str(disk.get("status", "")), "value": f"{disk.get('temp', '?')} °C", "status": "ok" if str(disk.get("status", "")).upper().startswith("DISK_OK") else "warn"}
                if used is not None:
                    item["progress"] = used
                items.append(item)
            return WidgetData(items=items)
        containers = (part("docker") or {}).get("containers") or []
        running_c = sum(1 for c in containers if str(c.get("state", "")).upper() == "RUNNING")
        vms = part("vms")
        if vms is None:
            # A switched-off VM service is an ordinary Unraid, not a broken card.
            vm_text = "?"
        else:
            domains = vms.get("domains")
            if domains is None:
                domains = vms.get("domain")
            domains = domains if isinstance(domains, list) else []
            vm_text = f"{sum(1 for v in domains if str(v.get('state', '')).upper() == 'RUNNING')} / {len(domains)}"
        return WidgetData(
            primary={"label": "Containers running", "value": running_c, "unit": f"/ {len(containers)}"},
            secondary=[{"label": "VMs", "value": vm_text}],
            metrics={"running": float(running_c)},
        )

    def demo(self, widget_kind: str, options: dict[str, Any], tick: int) -> WidgetData:
        cpu = fake.walk("unraid-cpu", tick, 6, 35)
        memory = fake.walk("unraid-mem", tick, 40, 52, period=600)
        if widget_kind == "system":
            return WidgetData(primary={"label": "CPU", "value": cpu, "unit": "%"},
                              secondary=[{"label": "Memory", "value": memory, "unit": "%", "metric": "memory"}, {"label": "Array", "value": 71.3, "unit": "%"}, {"label": "Since", "value": "2026-07-19"}],
                              metrics={"cpu": cpu, "memory": memory})
        if widget_kind == "array":
            return WidgetData(items=[{"title": n, "subtitle": "DISK_OK", "value": f"{int(fake.walk(n, tick, 33, 40, period=900))} °C", "status": "ok", "progress": p} for n, p in [("parity", 0), ("disk1", 88), ("disk2", 64), ("disk3", 41), ("cache", 55)]])
        if widget_kind == "open_files":
            sample = (("/mnt/user/media/example-video.mkv", "smbd", "nobody", "r"),
                      ("/mnt/user/backups/example-archive.tar", "smbd", "nobody", "rw"))
            items = [{"title": path, "subtitle": f"{process} · {user} · {mode}", "status": "warn" if "w" in mode else "ok"}
                     for path, process, user, mode in sample]
            return WidgetData(items=items)
        return WidgetData(primary={"label": "Containers running", "value": 14, "unit": "/ 16"}, secondary=[{"label": "VMs", "value": "2 / 3"}], metrics={"running": 14.0})


ADAPTER = UnraidAdapter()
