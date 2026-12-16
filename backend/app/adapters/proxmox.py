"""Proxmox VE: nodes, VMs and containers, with start, shutdown and reboot."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

from ..services import proxmox_tasks
from . import containers as containers_one
from . import demo as fake
from .base import (
    Action,
    Adapter,
    AdapterError,
    Ask,
    Context,
    Field,
    WidgetData,
    WidgetType,
    base_url,
    duration_short,
    human_bytes,
    measured,
    path_segment,
    percent,
    status_from_percent,
    worst,
)

#: The exact control actions this adapter accepts. Only creating a snapshot on
#: the single-guest card; rollback, deletion, stop, backup, migration and
#: resizing are absent, not merely hidden. Kept equal to the central registry
#: entry in ``services.action_security`` by the Proxmox action tests.
PROXMOX_CONTROL_ACTIONS = frozenset({"snapshot"})

#: A Proxmox snapshot name: a letter, then up to 39 letters, digits, _ or -.
_SNAPSHOT_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,39}$")
#: A node name safe as a path segment, and a Proxmox node name.
_NODE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

_SNAPSHOT_FIELD_HELP = "A letter followed by up to 39 letters, digits, underscores or hyphens."


class ProxmoxAdapter(Adapter):
    kind = "proxmox"
    #: Confirmed against a live Proxmox VE on 2026-09-08: the node, guest
    #: and summary cards, and one guest on its own. The token was made with
    #: Privilege Separation on, which is what turned up the empty node list.
    beta = False
    label = "Proxmox VE"
    category = "hosts"
    description = "Node load, VMs and containers, start and stop."
    icon = "proxmox"
    docs_url = "https://pve.proxmox.com/wiki/Proxmox_VE_API"
    fields = (
        Field("url", "URL", type="url", required=True, placeholder="https://pve.example.com:8006"),
        Field("token_id", "API token ID", required=True, placeholder="nexdeck@pve!dashboard", help="Datacenter > Permissions > API Tokens. PVEAuditor is enough for the cards; the start and shutdown buttons also need VM.PowerMgmt. With Privilege Separation on, a token inherits nothing from its user and needs those rights of its own."),
        Field("token_secret", "API token secret", type="password", secret=True, required=True),
        Field("insecure", "Ignore TLS errors", type="bool", default=True, help="Most installations use a self-signed certificate."),
    )
    widgets = (
        containers_one.one_of("guest", "One guest",
                              "One virtual machine or container: CPU, memory, disk, network and its state."),
        WidgetType(
            kind="node",
            label="Node",
            description="CPU, memory, storage and uptime of one node.",
            renderer="stats",
            default_size=(4, 2),
            refresh_seconds=20,
            metrics=("cpu", "memory"),
            options=(Field("node", "Node name", placeholder="pve", help="Empty means the first node."),),
        ),
        WidgetType(
            kind="guests",
            label="VMs and containers",
            description="Every guest with state and load, plus start, shutdown and reboot.",
            renderer="list",
            default_size=(4, 4),
            refresh_seconds=20,
            metrics=("running",),
            options=(
                Field("node", "Node name", placeholder="pve", help="Empty means all nodes."),
                Field("show_stopped", "Show stopped guests", type="bool", default=True),
            ),
        ),
        WidgetType(
            kind="map",
            label="Map",
            description="The cluster as a picture: its nodes, and under each node the machines and containers it runs, with how each stands.",
            renderer="topology",
            default_size=(6, 4),
            refresh_seconds=30,
            metrics=("running",),
            options=(Field("show_stopped", "Show stopped guests", type="bool", default=True),),
        ),
        WidgetType(
            kind="storage",
            label="Node storage",
            description="Storage datastores on every node: type, content, usage and state.",
            renderer="list",
            default_size=(4, 4),
            refresh_seconds=60,
        ),
        WidgetType(
            kind="summary",
            label="Cluster summary",
            description="Running guests and nodes in one number.",
            renderer="value",
            default_size=(2, 1),
            min_size=(1, 1),
            refresh_seconds=30,
            metrics=("running",),
        ),
    )

    def _headers(self, config: dict[str, Any]) -> dict[str, str]:
        return {"Authorization": f"PVEAPIToken={config.get('token_id', '')}={config.get('token_secret', '')}"}

    async def _get(self, config: dict[str, Any], ctx: Context, path: str, cache: float = 5) -> Any:
        payload = await ctx.get_json(f"{base_url(config)}/api2/json{path}", headers=self._headers(config), verify=not config.get("insecure", True), cache_seconds=cache)
        return payload.get("data")

    async def test(self, config: dict[str, Any], ctx: Context) -> str:
        version = await self._get(config, ctx, "/version", cache=0)
        nodes = await self._get(config, ctx, "/nodes", cache=0) or []
        said = f"Proxmox VE {version.get('version', '?')} with {len(nodes)} node(s)."
        # ⚠️ The connection can be perfectly fine and every card still empty:
        # a token without Sys.Audit sees its node listed with no figures, and
        # one without VM.Audit gets an empty guest list. Both are HTTP 200, so
        # only the token's own permissions tell them apart from an idle cluster.
        lacking = await self._lacking(config, ctx, cache=0)
        if lacking:
            said += f" The token lacks {' and '.join(lacking)}, so the cards will stay empty."
        return said

    async def _lacking(self, config: dict[str, Any], ctx: Context, cache: float = 60) -> list[str]:
        """The rights the cards read with that this token does not have.

        Read from ``/access/permissions``, which every token may ask about
        itself and which already holds what is inherited from ``/``. Empty
        when Proxmox will not say, so a doubt never turns into an error.
        """
        try:
            granted = await self._get(config, ctx, "/access/permissions", cache=cache) or {}
        except AdapterError:
            return []
        if not isinstance(granted, dict):
            return []
        return [f"{right} on {path}" for path, right in (("/nodes", "Sys.Audit"), ("/vms", "VM.Audit"))
                if not (granted.get(path) or {}).get(right)]

    async def choices(self, field: str, config: dict[str, Any], ctx: Context) -> list[tuple[str, str]]:
        """Every guest of the cluster, for the field that picks one."""
        if field != "which":
            return []
        found = await self._get(config, ctx, "/cluster/resources?type=vm") or []
        return sorted(
            (str(one.get("name") or one.get("vmid") or ""), f"{one.get('name') or one.get('vmid')} ({one.get('node', '?')})")
            for one in found if one.get("name") or one.get("vmid")
        )

    def _one_guest(self, options: dict[str, Any], guests: list[dict[str, Any]]) -> WidgetData:
        """One guest, with everything the cluster resource list already holds.

        No extra call: ``/cluster/resources`` carries CPU, memory, disk and the
        two network counters for every guest at once, so the card that shows
        one of them costs nothing the list did not already pay for.
        """
        wanted = str(options.get("which") or "").strip()
        if not wanted:
            raise AdapterError("No guest picked yet.", code="nothing_picked",
                               hint="Pick one in the widget settings.")
        guest = next((one for one in guests
                      if str(one.get("name") or "") == wanted or str(one.get("vmid") or "") == wanted), None)
        if guest is None:
            raise AdapterError(f"There is no guest called {wanted!r} in this cluster any more.", code="gone")
        state = str(guest.get("status") or "unknown")
        running = state == "running"
        cpu = round(float(guest.get("cpu") or 0) * 100, 1) if running and guest.get("cpu") is not None else None
        used = float(guest["mem"]) if running and guest.get("mem") is not None else None
        total = float(guest["maxmem"]) if guest.get("maxmem") else None
        extra: list[dict[str, Any]] = []
        disk = percent(guest.get("disk"), guest.get("maxdisk"))
        if disk is not None:
            extra.append({"label": "Storage", "value": disk, "unit": "%"})
        if guest.get("netin") is not None:
            extra.append({"label": "Network in", "value": human_bytes(float(guest["netin"]))})
        if guest.get("netout") is not None:
            extra.append({"label": "Network out", "value": human_bytes(float(guest["netout"]))})
        if guest.get("uptime"):
            extra.append({"label": "Uptime", "value": duration_short(guest.get("uptime"))})
        if guest.get("node"):
            extra.append({"label": "Node", "value": str(guest["node"])})
        actions = [offer for offer in (snapshot_offer(guest),) if offer is not None]
        return containers_one.card(
            title=wanted, state=state, ok_states=("running",),
            cpu=cpu, memory_used=used, memory_limit=total, extra=extra,
            actions=actions,
            history=bool(options.get("history", True)),
        )

    async def fetch(self, widget_kind: str, config: dict[str, Any], options: dict[str, Any], ctx: Context) -> WidgetData:
        # ⚠️ Before the node list. One guest is looked up in the cluster
        # resources and needs no node at all, so asking for one would be a
        # request thrown away and, on a token that sees no node, a refusal
        # about something this card does not use.
        if widget_kind == "guest":
            return self._one_guest(options, await self._get(config, ctx, "/cluster/resources?type=vm") or [])
        nodes = await self._get(config, ctx, "/nodes") or []
        # ⚠️ Answered, and empty. A Proxmox token with Privilege Separation on
        # inherits nothing from its user, so without ACL entries of its own
        # /nodes is HTTP 200 with nothing in it. The summary card then read
        # "0 / 0 guests, 0 nodes" and looked perfectly healthy, which is the
        # same mistake as drawing an unknown value as nought.
        if not nodes:
            raise AdapterError(
                "Proxmox answers, but this token sees no node.", code="no_nodes",
                hint="With Privilege Separation on, the token needs its own permission: "
                     "Sys.Audit on /nodes, and VM.Audit on /vms for the guests.",
            )
        if widget_kind == "storage":
            entries = await self._get(config, ctx, "/cluster/resources?type=storage") or []
            return storage_of(entries if isinstance(entries, list) else [], nodes)
        if widget_kind == "node":
            wanted = str(options.get("node") or "").strip()
            node = next((n for n in nodes if not wanted or n.get("node") == wanted), None)
            if node is None:
                raise AdapterError(f"There is no node named {wanted!r}.", code="no_such_node")
            # ⚠️ Listed, but without a single figure. Proxmox names every node
            # to anyone who may log in and leaves out CPU, memory and disk
            # where the token lacks Sys.Audit on it; the card read CPU 0 %.
            if node.get("status") == "online" and "maxmem" not in node:
                raise AdapterError(
                    f"Proxmox lists the node {node.get('node')!r}, but gives this token no figures for it.",
                    code="no_node_figures",
                    hint="The token needs Sys.Audit on /nodes. With Privilege Separation on, "
                         "grant it to the token itself, not only to its user.",
                )
            cpu = round(float(node.get("cpu") or 0) * 100, 1)
            memory = percent(node.get("mem"), node.get("maxmem"))
            disk = percent(node.get("disk"), node.get("maxdisk"))
            return WidgetData(
                status="bad" if node.get("status") != "online" else status_from_percent(worst(cpu, memory)),
                primary={"label": "CPU", "value": cpu, "unit": "%"},
                secondary=[
                    {"label": "Memory", "value": memory, "unit": "%", "metric": "memory"},
                    {"label": "Storage", "value": disk, "unit": "%"},
                    {"label": "Uptime", "value": duration_short(node.get("uptime"))},
                ],
                metrics=measured({"cpu": cpu, "memory": memory}),
                meta={"node": node.get("node")},
            )
        guests = await self._get(config, ctx, "/cluster/resources?type=vm") or []
        # ⚠️ An empty guest list is what a cluster without guests answers,
        # and also what a token without VM.Audit gets. Only the second is a
        # fault, and only the token's permissions say which one this is.
        if not guests and "VM.Audit on /vms" in await self._lacking(config, ctx):
            raise AdapterError(
                "Proxmox answers, but this token sees no virtual machine or container.", code="no_guests",
                hint="The token needs VM.Audit on /vms. With Privilege Separation on, "
                     "grant it to the token itself, not only to its user.",
            )
        running = [g for g in guests if g.get("status") == "running"]
        if widget_kind == "map":
            return map_of(nodes, guests, bool(options.get("show_stopped", True)))
        if widget_kind == "summary":
            return WidgetData(
                primary={"label": "Running guests", "value": len(running), "unit": f"/ {len(guests)}"},
                secondary=[{"label": "Nodes", "value": len(nodes)}, {"label": "Online", "value": sum(1 for n in nodes if n.get("status") == "online")}],
                metrics={"running": float(len(running))},
            )
        wanted = str(options.get("node") or "").strip()
        items = []
        for guest in sorted(guests, key=lambda g: (g.get("node", ""), g.get("name", ""))):
            if wanted and guest.get("node") != wanted:
                continue
            state = guest.get("status", "unknown")
            if state != "running" and not options.get("show_stopped", True):
                continue
            item = {
                "id": f"{guest.get('node')}/{guest.get('type')}/{guest.get('vmid')}",
                "title": guest.get("name") or str(guest.get("vmid")),
                "subtitle": f"{'LXC' if guest.get('type') == 'lxc' else 'VM'} {guest.get('vmid')} · {guest.get('node')}" + (f" · {human_bytes(guest.get('mem'))}" if state == "running" else ""),
                "status": "ok" if state == "running" else "bad",
                "state": state,
            }
            if state == "running":
                item["cpu"] = round(float(guest.get("cpu") or 0) * 100, 1)
                item["memory_percent"] = percent(guest.get("mem"), guest.get("maxmem"))
            items.append(item)
        return WidgetData(status="ok", items=items, secondary=[{"label": "Running", "value": len(running)}, {"label": "Total", "value": len(guests)}], metrics={"running": float(len(running))})

    async def things(self, config: dict[str, Any], ctx: Context) -> dict[str, Any] | None:
        """Every guest with its addresses where Proxmox knows them.

        ⚠️ Measured on 25.10.2026: an LXC names its addresses
        (``/interfaces``) while it runs; a VM only through its guest agent,
        which wants a privilege a read-only token does not have (HTTP 403).
        After the first refusal no other VM is asked in that round.
        """
        guests = await self._get(config, ctx, "/cluster/resources?type=vm", cache=60) or []
        found, agent_refused = [], False
        for guest in guests:
            if not isinstance(guest, dict) or guest.get("template"):
                continue
            addresses: list[str] = []
            path = f"/nodes/{guest.get('node')}/{guest.get('type')}/{guest.get('vmid')}"
            if guest.get("status") == "running":
                try:
                    if guest.get("type") == "lxc":
                        for one in await self._get(config, ctx, path + "/interfaces", cache=600) or []:
                            for key in ("inet", "inet6"):
                                if one.get("name") != "lo" and one.get(key):
                                    addresses.append(str(one[key]).split("/")[0])
                    elif not agent_refused:
                        answer = await self._get(config, ctx, path + "/agent/network-get-interfaces", cache=600) or {}
                        for one in answer.get("result") or []:
                            if one.get("name") != "lo":
                                addresses += [str(ip.get("ip-address")) for ip in one.get("ip-addresses") or [] if ip.get("ip-address")]
                except AdapterError:
                    agent_refused = agent_refused or guest.get("type") == "qemu"
            found.append({"kind": "guest", "key": str(guest.get("vmid")), "name": str(guest.get("name") or guest.get("vmid")),
                          "image": f"{'LXC' if guest.get('type') == 'lxc' else 'VM'} {guest.get('vmid')} · {guest.get('node')}",
                          "state": str(guest.get("status") or ""), "addresses": [one for one in addresses if not one.startswith(("127.", "::1", "fe80"))],
                          "ports": [], "host_network": False})
        host = urlsplit(base_url(config)).hostname
        return {"host": [host] if host else [], "things": found}

    async def action(self, widget_kind: str, action_id: str, params: dict[str, Any], config: dict[str, Any], options: dict[str, Any], ctx: Context) -> str:
        """Create one guest snapshot; nothing else is reachable here.

        The only accepted operation is ``snapshot`` on the single-guest
        ``guest`` card. Rollback, delete, stop, backup, migrate and resize are
        absent, not hidden. The node, guest type and vmid come from the card's
        latest read and are validated again here before any HTTP call.
        """
        if widget_kind != "guest" or action_id not in PROXMOX_CONTROL_ACTIONS:
            if action_id in ("start", "shutdown", "reboot"):
                # Keep the old path-segment refusal for callers of the retired
                # power actions (the path guard tests still exercise it).
                _legacy_guest_parts(params)
            raise AdapterError("Unknown Proxmox action.", code="no_such_action")
        node, kind, vmid = _snapshot_target(params)
        snapname = _snapshot_name(params.get("snapname"))
        vmstate: bool | None = None
        if params.get("vmstate") not in (None, ""):
            vmstate = _bool_param(params.get("vmstate"), "vmstate")
            if kind == "lxc" and vmstate:
                raise AdapterError(
                    "An LXC container cannot take a memory snapshot (vmstate).",
                    code="bad_param",
                    hint="Leave vmstate off for LXC guests.",
                )
        form: dict[str, Any] = {"snapname": snapname}
        if kind == "qemu" and vmstate is not None:
            form["vmstate"] = 1 if vmstate else 0
        response = await ctx.request(
            "POST",
            f"{base_url(config)}/api2/json/nodes/{node}/{kind}/{vmid}/snapshot",
            headers=self._headers(config),
            data=form,
            verify=not config.get("insecure", True),
            auth_errors=False,
        )
        if response.status_code in (401, 403):
            raise AdapterError(
                f"Proxmox refused the snapshot action with HTTP {response.status_code}. "
                "The API token may lack VM.Snapshot on this guest.",
                code="auth_failed",
                hint="With Privilege Separation on, grant VM.Snapshot on /vms/<vmid> to the token itself; see docs/setup/proxmox.md.",
            )
        if response.status_code >= 400:
            said = _refusal_text(response)
            raise AdapterError(
                f"Proxmox refused the snapshot of guest {vmid}: {said or f'HTTP {response.status_code}'}.",
                code="action_failed",
                hint="Check the guest and snapshot name; a task error has its own log in Proxmox.",
            )
        try:
            answer = response.json()
        except ValueError as failure:
            raise AdapterError(
                "Proxmox did not answer the snapshot request with JSON.",
                code="bad_response",
            ) from failure
        raw = answer.get("data") if isinstance(answer, dict) else None
        upid = raw.strip() if isinstance(raw, str) else ""
        if not upid:
            raise AdapterError(
                "Proxmox accepted the snapshot request but returned no task id; no snapshot is confirmed.",
                code="action_failed",
                hint="Read the guest in Proxmox before trying again.",
            )
        proxmox_tasks.remember_remote_task(ctx, upid)
        outcome = await proxmox_tasks.wait_for_task(ctx, config, node, upid)
        if outcome.ok:
            return f"Snapshot {snapname} taken on guest {vmid} ({node}) (UPID {upid})."
        if outcome.warnings:
            return f"Snapshot {snapname} finished with warnings on guest {vmid} ({node}): {outcome.exitstatus} (UPID {upid})."
        return f"Snapshot task is still running on {node} (UPID {upid}); check Proxmox for the result."

    def demo(self, widget_kind: str, options: dict[str, Any], tick: int) -> WidgetData:
        if widget_kind == "guest":
            data = containers_one.demo_card(str(options.get("which") or "pve-101"), tick, disk=False)
            offer = snapshot_offer({"node": "pve", "type": "qemu", "vmid": 101})
            if offer is not None:
                data.actions = [Action.model_validate(offer)]
            return data
        if widget_kind == "storage":
            gib = 1024 ** 3
            local_total, local_pct = 100 * gib, fake.walk("pve-local-pct", tick, 20, 30, period=900)
            lvm_total, lvm_pct = 200 * gib, fake.walk("pve-lvm-pct", tick, 45, 60, period=900)
            backup_total = 4 * 1024 * gib
            backup_used = round(backup_total * fake.walk("pve-backup-pct", tick, 55, 68, period=1800) / 100)
            return storage_of(
                [
                    {"type": "storage", "storage": "local", "node": "pve-a", "plugintype": "dir",
                     "content": "iso,vztmpl,backup", "status": "available", "active": 1, "enabled": 1,
                     "shared": 0, "used": round(local_total * local_pct / 100), "maxdisk": local_total},
                    {"type": "storage", "storage": "local-lvm", "node": "pve-a", "plugintype": "lvmthin",
                     "content": "images,rootdir", "status": "available", "active": 1, "enabled": 1,
                     "shared": 0, "used": round(lvm_total * lvm_pct / 100), "maxdisk": lvm_total},
                    {"type": "storage", "storage": "nas-backups", "node": "pve-a", "plugintype": "nfs",
                     "content": "backup", "status": "available", "active": 1, "enabled": 1,
                     "shared": 1, "used": backup_used, "maxdisk": backup_total},
                    {"type": "storage", "storage": "nas-backups", "node": "pve-b", "plugintype": "nfs",
                     "content": "backup", "status": "available", "active": 1, "enabled": 1,
                     "shared": 1, "used": backup_used, "maxdisk": backup_total},
                ],
                [{"node": "pve-a", "status": "online"}, {"node": "pve-b", "status": "online"}],
            )
        cpu = fake.walk("pve-cpu", tick, 8, 41)
        memory = fake.walk("pve-mem", tick, 55, 68, period=600)
        if widget_kind == "node":
            return WidgetData(primary={"label": "CPU", "value": cpu, "unit": "%"},
                              secondary=[{"label": "Memory", "value": memory, "unit": "%", "metric": "memory"}, {"label": "Storage", "value": 44.2, "unit": "%"}, {"label": "Uptime", "value": duration_short(41 * 86400 + tick)}],
                              metrics={"cpu": cpu, "memory": memory}, meta={"node": "pve"})
        guests = [("media", "qemu", 101), ("homeassistant", "qemu", 102), ("pihole", "lxc", 201), ("nexdeck", "lxc", 202), ("backup", "lxc", 203), ("windows-test", "qemu", 110)]
        if widget_kind == "map":
            second = [("gitea", "lxc", 301), ("nextcloud", "qemu", 302), ("monitoring", "lxc", 303)]
            return map_of(
                [{"node": "pve", "status": "online", "cpu": cpu / 100, "mem": memory, "maxmem": 100},
                 {"node": "pve2", "status": "online", "cpu": fake.walk("pve2-cpu", tick, 0.04, 0.3), "mem": 31, "maxmem": 100}],
                [{"node": "pve", "type": kind, "vmid": vmid, "name": name, "status": "stopped" if name == "windows-test" else "running"} for name, kind, vmid in guests]
                + [{"node": "pve2", "type": kind, "vmid": vmid, "name": name, "status": "running"} for name, kind, vmid in second],
                bool(options.get("show_stopped", True)),
            )
        items = []
        running = 0
        for _index, (name, kind, vmid) in enumerate(guests):
            state = "stopped" if name == "windows-test" else "running"
            running += state == "running"
            item = {"id": f"pve/{kind}/{vmid}", "title": name, "subtitle": f"{'LXC' if kind == 'lxc' else 'VM'} {vmid} · pve", "status": "ok" if state == "running" else "bad", "state": state}
            if state == "running":
                item["cpu"] = fake.walk(f"pve-{name}", tick, 0.3, 25 if kind == "lxc" else 60)
                item["memory_percent"] = fake.walk(f"pve-{name}-m", tick, 20, 80, period=500)
            items.append(item)
        if widget_kind == "summary":
            return WidgetData(primary={"label": "Running guests", "value": running, "unit": f"/ {len(guests)}"}, secondary=[{"label": "Nodes", "value": 1}, {"label": "Online", "value": 1}], metrics={"running": float(running)})
        return WidgetData(items=items, secondary=[{"label": "Running", "value": running}, {"label": "Total", "value": len(guests)}], metrics={"running": float(running)})


def _plain_node(value: Any) -> str | None:
    if not isinstance(value, str) or not value or ".." in value or not _NODE_NAME.fullmatch(value):
        return None
    return value


def _plain_vmid(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.isdigit():
        number = int(value)
        return number if number > 0 else None
    return None


def snapshot_offer(guest: dict[str, Any]) -> dict[str, Any] | None:
    """The snapshot button for one guest, or None when the guest is not usable.

    The node, type and vmid are the ones the card just read from Proxmox, so
    the button can only act on that guest. An unknown guest type offers no
    action rather than guessing qemu or lxc.
    """
    node = _plain_node(guest.get("node"))
    kind = guest.get("type")
    vmid = _plain_vmid(guest.get("vmid"))
    if node is None or kind not in ("qemu", "lxc") or vmid is None:
        return None
    return Action(
        id="snapshot",
        label="Take snapshot",
        icon="camera",
        confirm=True,
        params={"node": node, "type": kind, "vmid": vmid},
        asks=[Ask(name="snapname", label="Snapshot name", kind="text", placeholder="before-upgrade", max_length=40)],
    ).model_dump()


def _legacy_guest_parts(params: dict[str, Any]) -> tuple[str, str, str]:
    node, kind, vmid = params.get("node"), params.get("type"), params.get("vmid")
    if not (node and kind and vmid):
        raise AdapterError("The guest was not named completely.", code="missing_param")
    return path_segment(node, "The node"), path_segment(kind, "The guest type"), path_segment(vmid, "The guest number")


def _snapshot_target(params: dict[str, Any]) -> tuple[str, str, int]:
    node_raw, kind_raw, vmid_raw = params.get("node"), params.get("type"), params.get("vmid")
    if node_raw in (None, "") or kind_raw in (None, "") or vmid_raw in (None, ""):
        raise AdapterError("The guest was not named completely.", code="missing_param")
    node = _plain_node(node_raw)
    if node is None:
        raise AdapterError("The node name is not a plain node name.", code="bad_param")
    if not isinstance(kind_raw, str) or kind_raw not in ("qemu", "lxc"):
        raise AdapterError("The guest type is neither qemu nor lxc.", code="bad_param")
    if isinstance(vmid_raw, bool) or not isinstance(vmid_raw, int) or vmid_raw <= 0:
        raise AdapterError("The guest number is not a positive whole number.", code="bad_param")
    return node, kind_raw, vmid_raw


def _snapshot_name(value: Any) -> str:
    if not isinstance(value, str) or not _SNAPSHOT_NAME.fullmatch(value):
        raise AdapterError(
            "The snapshot name is not valid.",
            code="bad_param",
            hint=_SNAPSHOT_FIELD_HELP,
        )
    return value


def _bool_param(value: Any, what: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off"):
            return False
    raise AdapterError(f"The {what} value is not a yes or no.", code="bad_param")


def _refusal_text(response: Any) -> str:
    try:
        body = response.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    message = body.get("message")
    if isinstance(message, str) and message.strip():
        return message.strip()[:200]
    errors = body.get("errors")
    if isinstance(errors, dict) and errors:
        return str(next(iter(errors.values())))[:200]
    return ""


#: How many datastores the storage card lists at once, and how many content
#: names one row spells out before it says how many more there are.
MAX_DATASTORES = 50
MAX_CONTENT_NAMES = 5


def _json_number(value: Any) -> float | None:
    """A real number from the API, or None for missing, null or non-numeric."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _json_flag(value: Any) -> bool | None:
    """A 0/1 or true/false flag, or None when the field does not say."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes"):
        return True
    if text in ("0", "false", "no"):
        return False
    return None


def _content_names(entry: dict[str, Any]) -> list[str]:
    content = entry.get("content")
    if isinstance(content, str):
        names = [part.strip() for part in content.split(",")]
    elif isinstance(content, (list, tuple)):
        names = [str(part).strip() for part in content]
    else:
        return []
    return [name for name in names if name]


def _bounded_content(names: list[str]) -> str:
    if not names:
        return "?"
    shown = names[:MAX_CONTENT_NAMES]
    more = len(names) - len(shown)
    return ", ".join(shown) + (f" (+{more})" if more else "")


def _entry_total(entry: dict[str, Any]) -> float | None:
    total = _json_number(entry.get("total"))
    return total if total is not None else _json_number(entry.get("maxdisk"))


def _storage_offline(entry: dict[str, Any], node_online: bool | None) -> bool:
    if node_online is False:
        return True
    if _json_flag(entry.get("active")) is False:
        return True
    status = entry.get("status")
    return isinstance(status, str) and bool(status.strip()) and status.strip().lower() != "available"


def storage_of(entries: list[dict[str, Any]], nodes: list[dict[str, Any]]) -> WidgetData:
    """The cluster's datastores, grouped by name across the nodes that carry them.

    Reads storage entries from ``/cluster/resources?type=storage`` and node
    state from ``/nodes``. A shared datastore is reported once per node and is
    counted once; a local datastore is summed over its nodes. Offline,
    disabled, unknown and a genuine zero stay distinct.
    """
    node_status = {
        str(node.get("node")): node.get("status")
        for node in nodes if isinstance(node, dict) and node.get("node") is not None
    }
    groups: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        kind = entry.get("type")
        if kind is not None and str(kind) != "storage":
            continue
        name = str(entry.get("storage") or "").strip()
        if not name:
            continue
        groups.setdefault(name, []).append(entry)
    names = sorted(groups)
    shown = names[:MAX_DATASTORES]
    items: list[dict[str, Any]] = []
    overall = "ok"
    for name in shown:
        group = groups[name]
        node_names = sorted({
            str(entry.get("node")).strip() for entry in group
            if entry.get("node") is not None and str(entry.get("node")).strip()
        })
        offlines: list[bool] = []
        for entry in group:
            node_name = str(entry.get("node") or "")
            node_online = node_status.get(node_name) == "online" if node_name in node_status else None
            offlines.append(_storage_offline(entry, node_online))
        offline = any(offlines)
        enabled_flags = [_json_flag(entry.get("enabled")) for entry in group]
        disabled = any(flag is False for flag in enabled_flags)
        active_flags = [_json_flag(entry.get("active")) for entry in group]
        shared_flags = [flag for flag in (_json_flag(entry.get("shared")) for entry in group) if flag is not None]
        shared: bool | None = any(shared_flags) if shared_flags else None
        used_values = [_json_number(entry.get("used")) for entry in group]
        total_values = [_entry_total(entry) for entry in group]
        if shared is True:
            # One backing store reported on every node it is mounted on.
            used = next((value for value in used_values if value is not None), None)
            total = next((value for value in total_values if value is not None), None)
        else:
            used = None if any(value is None for value in used_values) else sum(
                value for value in used_values if value is not None
            )
            total = None if any(value is None for value in total_values) else sum(
                value for value in total_values if value is not None
            )
        avail = max(0.0, total - used) if used is not None and total is not None else None
        share = percent(used, total)
        types = sorted({
            str(entry.get("plugintype") or (entry.get("type") if entry.get("type") not in (None, "storage") else "") or "").strip()
            for entry in group
        } - {""})
        type_text = ", ".join(types) if types else "?"
        contents: list[str] = []
        for entry in group:
            for content_name in _content_names(entry):
                if content_name not in contents:
                    contents.append(content_name)
        content_text = _bounded_content(contents)
        status_present = any(
            isinstance(entry.get("status"), str) and str(entry.get("status")).strip() for entry in group
        )
        active_true = any(flag is True for flag in active_flags)
        active_false = any(flag is False for flag in active_flags)
        state_known = offline or active_true or active_false or status_present
        if offline:
            row_status = "bad"
            overall = "bad"
            active_text = "offline"
        elif disabled:
            row_status = "warn"
            if overall == "ok":
                overall = "warn"
            active_text = "active on some nodes" if active_true and active_false else (
                "active" if active_true else ("inactive" if active_false else "active?")
            )
        elif not state_known:
            row_status = "unknown"
            active_text = "active?"
        else:
            row_status = status_from_percent(share)
            if row_status == "bad":
                overall = "bad"
            elif row_status == "warn" and overall == "ok":
                overall = "warn"
            active_text = "active on some nodes" if active_true and active_false else (
                "active" if active_true else ("inactive" if active_false else "active?")
            )
        enabled_text = "disabled" if disabled else (
            "enabled" if any(flag is True for flag in enabled_flags) else "enabled?"
        )
        shared_text = "shared" if shared is True else ("not shared" if shared is False else "shared?")
        node_text = ", ".join(node_names) if node_names else "?"
        used_text = human_bytes(used) if used is not None else "?"
        total_text = human_bytes(total) if total is not None else "?"
        avail_text = human_bytes(avail) if avail is not None else "?"
        item: dict[str, Any] = {
            "id": f"storage/{name}",
            "title": name,
            "subtitle": f"{node_text} · {type_text} · {content_text} · {used_text} / {total_text} · "
                        f"{avail_text} free · {', '.join((active_text, enabled_text, shared_text))}",
            "status": row_status,
        }
        if share is not None:
            item["value"] = f"{share:.1f} %"
            item["progress"] = share
        else:
            item["value"] = "?"
        items.append(item)
    return WidgetData(
        status=overall if items else "ok",
        items=items,
        meta={"total": len(names), "shown": len(items), "truncated": len(names) > len(items)},
    )


def map_of(nodes: list[dict[str, Any]], guests: list[dict[str, Any]], show_stopped: bool) -> WidgetData:
    """The cluster as a tree: the cluster on top, its nodes, each node's guests under it.

    Every place is ``{id, name, kind, parent, status, detail}``, the shape
    the topology card draws whatever it came from.
    """
    places: list[dict[str, Any]] = [{"id": "cluster", "name": "Cluster", "kind": "cluster", "parent": None, "status": "ok", "detail": f"{len(nodes)} node(s)"}]
    down_nodes = 0
    for node in sorted(nodes, key=lambda one: str(one.get("node") or "")):
        name = str(node.get("node") or "?")
        online = node.get("status") == "online"
        down_nodes += not online
        if not online:
            detail = "offline"
        elif "maxmem" not in node:
            detail = "online"  # listed without figures: no Sys.Audit, and nought would be a lie
        else:
            detail = f"CPU {round(float(node.get('cpu') or 0) * 100)}% · RAM {round(percent(node.get('mem'), node.get('maxmem')) or 0)}%"
        places.append({"id": f"node/{name}", "name": name, "kind": "host", "parent": "cluster", "status": "ok" if online else "bad", "detail": detail})
    known = {place["id"] for place in places}
    running = 0
    for guest in sorted(guests, key=lambda one: (str(one.get("node") or ""), int(one.get("vmid") or 0))):
        state = str(guest.get("status") or "unknown")
        running += state == "running"
        if state != "running" and not show_stopped:
            continue
        parent = f"node/{guest.get('node')}"
        places.append({
            "id": f"{guest.get('node')}/{guest.get('type')}/{guest.get('vmid')}",
            "name": str(guest.get("name") or guest.get("vmid")),
            "kind": "container" if guest.get("type") == "lxc" else "vm",
            "parent": parent if parent in known else "cluster",
            "status": "ok" if state == "running" else "unknown",
            "detail": f"{'LXC' if guest.get('type') == 'lxc' else 'VM'} {guest.get('vmid')}",
        })
    return WidgetData(
        status="bad" if down_nodes else "ok",
        primary={"label": "Running guests", "value": running, "unit": f"/ {len(guests)}"},
        metrics={"running": float(running)},
        meta={"topology": {"places": places}},
    )


ADAPTER = ProxmoxAdapter()
