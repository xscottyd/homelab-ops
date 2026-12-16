"""Docker Engine API over the socket or TCP.

Covers plain Docker, Synology's Container Manager, Unraid's Docker and any
other host that exposes the engine socket. Talks HTTP to the engine directly
through httpx, without the docker SDK.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from ..services import icons
from . import containers as containers_one
from . import demo as fake
from .base import (
    Action,
    Adapter,
    AdapterError,
    Context,
    Field,
    Unreachable,
    WidgetData,
    WidgetType,
    human_bytes,
    outbound_client,
    path_segment,
    percent,
    ring_of,
    status_from_percent,
)

DEFAULT_HOST = "unix:///var/run/docker.sock"
STATS_PARALLEL = 8
#: Registry digest lookups are anonymous queries to the engine's distribution
#: endpoint: few at once, and a hard ceiling so a host with hundreds of images
#: cannot turn one widget refresh into a registry sweep.
UPDATE_PARALLEL = 4
UPDATE_IMAGES_LIMIT = 32

CONTAINER_ACTIONS = {
    "start": Action(id="start", label="Start", icon="play"),
    "stop": Action(id="stop", label="Stop", icon="square", confirm=True, danger=True),
    "restart": Action(id="restart", label="Restart", icon="rotate-cw", confirm=True),
    "pause": Action(id="pause", label="Pause", icon="pause"),
    "unpause": Action(id="unpause", label="Resume", icon="play"),
}

#: The mediated one-container update/recreate action. It is kept out of
#: ``CONTAINER_ACTIONS`` because that dict is also the raw lifecycle allowlist
#: shared with the Portainer adapter, and ``update`` is not a Docker lifecycle
#: endpoint: it runs the workflow in ``services.docker_updates``. Its label and
#: icon match the existing translated "Update" action used for Unraid.
UPDATE_ACTION = Action(id="update", label="Update", icon="download", confirm=True)
#: Everything the central control policy registers for the docker adapter.
DOCKER_CONTROL_ACTIONS = frozenset(CONTAINER_ACTIONS) | {"update"}


def docker_client(config: dict[str, Any]) -> httpx.AsyncClient:
    """A client bound to the configured engine address."""
    host = str(config.get("host") or DEFAULT_HOST).strip()
    if host.startswith("unix://"):
        transport = httpx.AsyncHTTPTransport(uds=host[len("unix://"):])
        # ⚠️ The one client that does not go anywhere by name: the socket is a
        # file, and "docker" in the address is a placeholder httpx needs, not a
        # host anybody resolves. The outbound guard would refuse it for that.
        return outbound_client(guard=False, transport=transport, base_url="http://docker", timeout=20)
    if host.startswith("tcp://"):
        host = "http://" + host[len("tcp://"):]
    verify = not bool(config.get("insecure"))
    return outbound_client(base_url=host.rstrip("/"), timeout=20, verify=verify)


def _client(config: dict[str, Any], ctx: Context) -> httpx.AsyncClient:
    client = ctx.cache.get("docker_client")
    if client is None or client.is_closed:
        client = docker_client(config)
        ctx.cache["docker_client"] = client
    return client


async def engine_get(config: dict[str, Any], ctx: Context, path: str, params: dict[str, Any] | None = None) -> Any:
    client = _client(config, ctx)
    try:
        response = await client.get(path, params=params)
    except httpx.HTTPError as error:
        raise Unreachable(f"The Docker engine could not be reached: {error.__class__.__name__}.") from error
    if response.status_code == 403:
        raise AdapterError("The Docker engine refused the request.", code="forbidden",
                           hint="Is the socket mounted read-only, or is a socket proxy blocking this call?")
    if response.status_code == 404:
        raise AdapterError("The Docker engine could not find it.", code="not_found",
                           hint="The container or image may have been removed or renamed.")
    if response.status_code >= 400:
        raise AdapterError(f"The Docker engine answered with HTTP {response.status_code}.", code="http_error")
    return response.json()


def _engine_error(response: httpx.Response) -> AdapterError:
    """An actionable error carrying the engine's own message when it sent one."""
    if response.status_code == 403:
        return AdapterError(
            "The Docker engine refused the request.", code="forbidden",
            hint="Is the socket mounted read-only, or is a socket proxy blocking this call?",
        )
    detail = ""
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        detail = str(body.get("message") or body.get("error") or "").strip()
    if not detail:
        detail = f"The Docker engine answered with HTTP {response.status_code}."
    return AdapterError(detail, code="action_failed")


async def engine_post(config: dict[str, Any], ctx: Context, path: str) -> None:
    client = _client(config, ctx)
    try:
        response = await client.post(path)
    except httpx.HTTPError as error:
        raise Unreachable(f"The Docker engine could not be reached: {error.__class__.__name__}.") from error
    if response.status_code == 304:
        return
    if response.status_code >= 400:
        error = _engine_error(response)
        raise AdapterError(error.message, code="action_failed")


async def engine_post_json(
    config: dict[str, Any], ctx: Context, path: str,
    params: dict[str, Any] | None = None, *, json_body: dict[str, Any] | None = None,
) -> Any:
    """A POST that may carry query parameters and a JSON body, returning the engine's JSON answer.

    Used by the mediated update workflow (pull, create, rename, start). A 204 or
    an empty body is ``None``; Docker's pull progress stream (concatenated JSON
    objects, one per line) is returned as a list of those objects.
    """
    client = _client(config, ctx)
    try:
        response = await client.post(path, params=params, json=json_body)
    except httpx.HTTPError as error:
        raise Unreachable(f"The Docker engine could not be reached: {error.__class__.__name__}.") from error
    if response.status_code == 304 or response.status_code == 204:
        return None
    if response.status_code >= 400:
        raise _engine_error(response)
    if not response.content:
        return None
    try:
        return response.json()
    except ValueError:
        parsed: list[Any] = []
        for line in response.text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                parsed.append(json.loads(line))
            except ValueError:
                continue
        return parsed or None


async def engine_delete(
    config: dict[str, Any], ctx: Context, path: str, params: dict[str, Any] | None = None,
) -> None:
    """A DELETE against the engine, with the same auth, transport and error mapping as the other helpers."""
    client = _client(config, ctx)
    try:
        response = await client.delete(path, params=params)
    except httpx.HTTPError as error:
        raise Unreachable(f"The Docker engine could not be reached: {error.__class__.__name__}.") from error
    if response.status_code in (204, 304):
        return
    if response.status_code >= 400:
        raise _engine_error(response)


async def registry_digest(config: dict[str, Any], ctx: Context, reference: str) -> str | None:
    """The registry's digest for an image reference, or None when it cannot be known.

    Uses the engine's own anonymous distribution query: no registry credentials
    are sent. A 404/500, a refused/blocked route or an answer without a digest
    all mean unknown, never "up to date".
    """
    path = f"/distribution/{quote(reference, safe='/:@')}/json"
    try:
        answer = await engine_get(config, ctx, path)
    except (AdapterError, ValueError):
        return None
    if not isinstance(answer, dict):
        return None
    descriptor = answer.get("Descriptor")
    digest = descriptor.get("Digest") if isinstance(descriptor, dict) else None
    if not isinstance(digest, str) or not digest.strip():
        digest = answer.get("Digest") or answer.get("digest")
    if isinstance(digest, str) and digest.strip():
        return digest.strip()
    return None


def log_lines(raw: bytes, tty: bool) -> list[str]:
    """Docker's log as lines, with the time cut to the clock.

    Without a terminal each frame comes with eight bytes of header; with one,
    the stream is the text itself.
    """
    if tty:
        text = raw.decode("utf-8", "replace")
    else:
        out, at = [], 0
        while at + 8 <= len(raw):
            size = int.from_bytes(raw[at + 4:at + 8], "big")
            out.append(raw[at + 8:at + 8 + size].decode("utf-8", "replace"))
            at += 8 + size
        text = "".join(out)
    return [_STAMP.sub(r"\1 ", line) for line in text.splitlines() if line.strip()]


_STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T(\d{2}:\d{2}:\d{2})\.\d+Z ")


def container_thing(entry: dict[str, Any]) -> dict[str, Any]:
    """A container of Docker's list as a thing of the inventory (roadmap M5), with the ports it publishes."""
    ports = sorted({int(one["PublicPort"]) for one in entry.get("Ports") or [] if isinstance(one, dict) and one.get("PublicPort")})
    return {"kind": "container", "key": container_name(entry), "name": container_name(entry), "image": str(entry.get("Image") or ""),
            "state": str(entry.get("State") or ""), "addresses": [], "ports": ports,
            "host_network": str((entry.get("HostConfig") or {}).get("NetworkMode") or "") == "host"}


def container_name(entry: dict[str, Any]) -> str:
    names = entry.get("Names") or []
    return names[0].lstrip("/") if names else entry.get("Id", "")[:12]


def container_health(entry: dict[str, Any]) -> str | None:
    """The health check the engine put in the status text, or None.

    ``/containers/json`` carries the health state only inside ``Status``
    ("Up 2 hours (healthy)", "(unhealthy)", "(health: starting)"). A container
    without a health check has no marker and is honestly ``None``, not healthy.
    """
    status = str(entry.get("Status") or "")
    match = re.search(r"\((healthy|unhealthy)\)", status)
    if match:
        return match.group(1)
    if re.search(r"\(health:\s*starting\)", status):
        return "starting"
    return None


def _image_repo(reference: str) -> str:
    """The repository part of an image reference, without tag or digest."""
    name = reference.split("@", 1)[0]
    head, sep, tail = name.rpartition("/")
    if ":" in tail:
        tail = tail.split(":", 1)[0]
        name = f"{head}/{tail}" if sep else tail
    return name


def _repo_key(repository: str) -> str:
    for prefix in ("docker.io/library/", "index.docker.io/library/", "registry-1.docker.io/library/"):
        if repository.startswith(prefix):
            return repository[len(prefix):]
    return repository


def local_image_digests(images: list[Any], reference: str, image_id: str | None = None) -> set[str]:
    """The digests the engine has locally for this image reference.

    Matches the container's image id when it has one, and the repository and tag
    in ``RepoTags`` otherwise. A locally built image has no ``RepoDigests`` at
    all, which is an empty set, not a claim that anything is up to date.
    """
    if not reference:
        return set()
    if "@" in reference:
        digest = reference.split("@", 1)[1].strip()
        if digest:
            return {digest}
    repo = _repo_key(_image_repo(reference))
    matching: list[dict[str, Any]] = []
    for image in images:
        if not isinstance(image, dict):
            continue
        if image_id and image.get("Id") == image_id:
            matching.append(image)
        elif reference in (image.get("RepoTags") or []):
            matching.append(image)
    digests: set[str] = set()
    for image in matching:
        for entry in image.get("RepoDigests") or []:
            if not isinstance(entry, str) or "@" not in entry:
                continue
            name, _, digest = entry.partition("@")
            if digest and _repo_key(name) == repo:
                digests.add(digest)
    return digests


def engine_version_fact(version: dict[str, Any]) -> dict[str, str] | None:
    """The engine Version and API version as one secondary fact, when present."""
    engine = str(version.get("Version") or "").strip()
    if not engine:
        return None
    api = str(version.get("ApiVersion") or "").strip()
    value = f"{engine} · API {api}" if api else engine
    return {"label": "Version", "value": value}


def cpu_percent(stats: dict[str, Any]) -> float | None:
    cpu = stats.get("cpu_stats") or {}
    pre = stats.get("precpu_stats") or {}
    try:
        cpu_delta = cpu["cpu_usage"]["total_usage"] - pre["cpu_usage"]["total_usage"]
        system_delta = cpu["system_cpu_usage"] - pre["system_cpu_usage"]
    except (KeyError, TypeError):
        return None
    if system_delta <= 0 or cpu_delta < 0:
        return None
    cpus = cpu.get("online_cpus") or len((cpu.get("cpu_usage") or {}).get("percpu_usage") or []) or 1
    return round(cpu_delta / system_delta * cpus * 100, 1)


def memory_used(stats: dict[str, Any]) -> tuple[float | None, float | None]:
    memory = stats.get("memory_stats") or {}
    usage = memory.get("usage")
    if usage is None:
        return None, None
    inner = memory.get("stats") or {}
    cache = inner.get("inactive_file", inner.get("cache", 0)) or 0
    return float(usage - cache), float(memory.get("limit") or 0) or None


class DockerAdapter(Adapter):
    kind = "docker"
    label = "Docker"
    category = "hosts"
    description = "Containers with state, CPU and memory; start, stop and restart; logs."
    icon = "docker"
    #: Seen against a live Docker 29.7.2 through a TCP proxy (06.09.2026),
    #: containers, summary, load and the log tailer.
    beta = False
    docs_url = "https://docs.docker.com/engine/api/"
    fields = (
        Field("host", "Engine address", default=DEFAULT_HOST, required=True,
              help="unix:///var/run/docker.sock (mount it into the container) or tcp://host:2375.",
              placeholder=DEFAULT_HOST),
        Field("insecure", "Ignore TLS errors", type="bool", default=False),
    )
    widgets = (
        WidgetType(
            kind="containers",
            label="Containers",
            description="Every container with its state, CPU and memory, plus start, stop and restart.",
            renderer="list",
            default_size=(4, 4),
            min_size=(2, 2),
            refresh_seconds=15,
            metrics=("running",),
            options=(
                Field("filter", "Name filter", placeholder="media-", help="Only containers whose name contains this."),
                Field("show_stopped", "Show stopped containers", type="bool", default=True),
                Field("stats", "Load CPU and memory", type="bool", default=True, help="Costs one request per running container."),
            ),
        ),
        containers_one.one_of("container", "One container",
                              "Everything one container reports: CPU, memory, network, disk and its state."),
        WidgetType(
            kind="summary",
            label="Container summary",
            description="Running, stopped and total, in one number.",
            renderer="value",
            default_size=(2, 1),
            min_size=(1, 1),
            refresh_seconds=20,
            ring=True,
            metrics=("running",),
        ),
        WidgetType(
            kind="load",
            label="Docker load",
            description="Combined CPU and memory of all running containers.",
            renderer="stats",
            default_size=(3, 2),
            refresh_seconds=20,
            metrics=("cpu", "memory"),
        ),
        WidgetType(
            kind="logs",
            label="Container logs",
            description="Live tail of one container's log.",
            renderer="log",
            default_size=(6, 4),
            min_size=(3, 2),
            refresh_seconds=3600,
            options=(
                Field("container", "Container name", required=True, placeholder="radarr"),
                Field("lines", "Lines to keep", type="number", default=200),
            ),
        ),
    )

    async def test(self, config: dict[str, Any], ctx: Context) -> str:
        version = await engine_get(config, ctx, "/version")
        return f"Docker {version.get('Version', '?')} on {version.get('Os', '?')}/{version.get('Arch', '?')}."

    async def list_containers(self, config: dict[str, Any], ctx: Context) -> list[dict[str, Any]]:
        return await engine_get(config, ctx, "/containers/json", params={"all": 1})

    async def _engine_version(self, config: dict[str, Any], ctx: Context) -> dict[str, Any]:
        try:
            version = await engine_get(config, ctx, "/version")
        except AdapterError:
            return {}
        return version if isinstance(version, dict) else {}

    async def _updates(self, config: dict[str, Any], ctx: Context,
                       containers: list[dict[str, Any]]) -> dict[str, bool | None]:
        """update_available per unique container image reference.

        One ``/images/json`` read plus one bounded, deduplicated, concurrency-
        capped registry query per unique image reference. Unknown stays None.
        """
        image_ids: dict[str, str] = {}
        for entry in containers:
            reference = str(entry.get("Image") or "")
            if reference and reference not in image_ids:
                image_ids[reference] = str(entry.get("ImageID") or "")
        references = sorted(image_ids)
        if not references:
            return {}
        try:
            images = await engine_get(config, ctx, "/images/json")
        except AdapterError:
            images = []
        if not isinstance(images, list):
            images = []
        result: dict[str, bool | None] = {reference: None for reference in references}
        semaphore = asyncio.Semaphore(UPDATE_PARALLEL)

        async def one(reference: str) -> tuple[str, bool | None]:
            local = local_image_digests(images, reference, image_ids.get(reference) or None)
            if not local:
                return reference, None
            async with semaphore:
                remote = await registry_digest(config, ctx, reference)
            if not remote:
                return reference, None
            return reference, remote not in local

        checked = references[:UPDATE_IMAGES_LIMIT]
        for reference, available in await asyncio.gather(*(one(ref) for ref in checked)):
            result[reference] = available
        return result

    async def fetch(self, widget_kind: str, config: dict[str, Any], options: dict[str, Any], ctx: Context) -> WidgetData:
        if widget_kind == "logs":
            return WidgetData(meta={"container": options.get("container") or "", "lines": int(options.get("lines") or 200)})
        containers = await self.list_containers(config, ctx)
        if widget_kind == "container":
            return await self._one(config, options, ctx, containers)
        running = [c for c in containers if c.get("State") == "running"]
        if widget_kind == "summary":
            stopped = len(containers) - len(running)
            version = await self._engine_version(config, ctx)
            secondary = [{"label": "Stopped", "value": stopped}]
            fact = engine_version_fact(version)
            if fact:
                secondary.append(fact)
            meta: dict[str, Any] = {"ring": ring_of(("Running", len(running)), ("Stopped", stopped))}
            if str(version.get("Version") or "").strip():
                meta["engine_version"] = str(version["Version"]).strip()
            if str(version.get("ApiVersion") or "").strip():
                meta["api_version"] = str(version["ApiVersion"]).strip()
            return WidgetData(
                status="warn" if stopped else "ok",
                primary={"label": "Running", "value": len(running), "unit": f"/ {len(containers)}"},
                secondary=secondary,
                meta=meta,
                metrics={"running": float(len(running))},
            )
        stats = await self._stats(config, ctx, running) if (widget_kind == "load" or options.get("stats", True)) else {}
        if widget_kind == "load":
            cpu = round(sum(s[0] or 0 for s in stats.values()), 1)
            memory = sum(s[1] or 0 for s in stats.values())
            return WidgetData(
                status=status_from_percent(cpu, 300, 600),
                # Per core, as docker stats counts it: eight busy cores are 800.
                primary={"label": "CPU", "value": cpu, "unit": "%", "share": False},
                secondary=[
                    {"label": "Memory", "value": human_bytes(memory), "metric": "memory"},
                    {"label": "Containers", "value": len(running)},
                ],
                metrics={"cpu": cpu, "memory": memory / (1024 * 1024)},
                meta={"cpu_unit": "%", "memory_unit": "MB"},
            )
        needle = str(options.get("filter") or "").lower()
        updates = await self._updates(config, ctx, containers)
        items = []
        for entry in sorted(containers, key=container_name):
            name = container_name(entry)
            if needle and needle not in name.lower():
                continue
            state = entry.get("State", "unknown")
            if state != "running" and not options.get("show_stopped", True):
                continue
            health = container_health(entry)
            image = str(entry.get("Image") or "")
            update_available = updates.get(image)
            if state == "running":
                if health == "unhealthy" or update_available is True:
                    item_status = "warn"
                elif health == "starting":
                    item_status = "unknown"
                else:
                    item_status = "ok"
            else:
                item_status = "warn" if state in ("paused", "restarting") else "bad"
            item: dict[str, Any] = {
                "id": entry.get("Id", "")[:12],
                "title": name,
                "subtitle": entry.get("Status", ""),
                "image": image,
                "image_id": str(entry.get("ImageID") or ""),
                "health": health,
                "update_available": update_available,
                # The logo stands where the dot was; the dot moves onto its corner.
                **icons.logo_fields(entry.get("Image", ""), name, entry.get("Labels")),
                "status": item_status,
                "state": state,
                "actions": self._actions_for(state, entry.get("Id", ""), include_update=True),
            }
            usage = stats.get(entry.get("Id", ""))
            if usage:
                cpu, mem, limit = usage
                item["cpu"] = cpu
                item["memory"] = human_bytes(mem)
                item["memory_percent"] = percent(mem, limit)
                item["value"] = f"{cpu:.0f}%" if cpu is not None else ""
            items.append(item)
        stopped = [i for i in items if i["state"] != "running"]
        return WidgetData(
            status="warn" if stopped else "ok",
            items=items,
            secondary=[{"label": "Running", "value": len(items) - len(stopped)}, {"label": "Stopped", "value": len(stopped)}],
            metrics={"running": float(len(running))},
        )

    async def choices(self, field: str, config: dict[str, Any], ctx: Context) -> list[tuple[str, str]]:
        """The containers on this engine, for the field that picks one."""
        if field != "which":
            return []
        found = await self.list_containers(config, ctx)
        return [(container_name(entry), container_name(entry)) for entry in sorted(found, key=container_name)]

    async def _one(self, config: dict[str, Any], options: dict[str, Any], ctx: Context,
                   found: list[dict[str, Any]]) -> WidgetData:
        """One container, with everything the engine says about it.

        ⚠️ Held by name, not by id. A container keeps its name and gets a new
        id every time it is rebuilt, so a card pinned to an id would go blank
        the first time somebody pulled a new image.
        """
        wanted = str(options.get("which") or "").strip()
        if not wanted:
            raise AdapterError("No container picked yet.", code="nothing_picked",
                               hint="Pick one in the widget settings.")
        entry = next((one for one in found if container_name(one) == wanted), None)
        if entry is None:
            raise AdapterError(f"There is no container called {wanted!r} on this engine any more.",
                               code="gone", hint="It may have been renamed or removed.")
        state = str(entry.get("State", "unknown"))
        history = bool(options.get("history", True))
        cpu = used = limit = None
        extra: list[dict[str, Any]] = []
        if state == "running":
            try:
                stats = await engine_get(config, ctx, f"/containers/{entry['Id']}/stats", params={"stream": "false"})
            except AdapterError:
                stats = {}
            cpu = cpu_percent(stats)
            used, limit = memory_used(stats)
            # ⚠️ These four are in every answer the engine gives and were
            # thrown away by every card until now. They are the numbers people
            # open a container's page for.
            networks = (stats.get("networks") or {}).values()
            got_in = sum(float(one.get("rx_bytes") or 0) for one in networks)
            got_out = sum(float(one.get("tx_bytes") or 0) for one in networks)
            if networks:
                extra.append({"label": "Network in", "value": human_bytes(got_in)})
                extra.append({"label": "Network out", "value": human_bytes(got_out)})
            blocks = ((stats.get("blkio_stats") or {}).get("io_service_bytes_recursive") or [])
            read = sum(float(one.get("value") or 0) for one in blocks if str(one.get("op", "")).lower() == "read")
            wrote = sum(float(one.get("value") or 0) for one in blocks if str(one.get("op", "")).lower() == "write")
            if blocks:
                extra.append({"label": "Disk read", "value": human_bytes(read)})
                extra.append({"label": "Disk written", "value": human_bytes(wrote)})
            pids = (stats.get("pids_stats") or {}).get("current")
            if pids is not None:
                extra.append({"label": "Processes", "value": int(pids)})
        if entry.get("Status"):
            extra.append({"label": "Running since", "value": str(entry["Status"])})
        if entry.get("Image"):
            extra.append({"label": "Image", "value": str(entry["Image"])})
        return containers_one.card(
            title=wanted, state=state, ok_states=("running",),
            cpu=cpu, memory_used=used, memory_limit=limit,
            extra=extra, history=history, cpu_per_core=True,
            actions=self._actions_for(state, entry.get("Id", ""), include_update=True),
        )

    async def _stats(self, config: dict[str, Any], ctx: Context, running: list[dict[str, Any]]) -> dict[str, tuple[float | None, float | None, float | None]]:
        semaphore = asyncio.Semaphore(STATS_PARALLEL)

        async def one(entry: dict[str, Any]) -> tuple[str, tuple[float | None, float | None, float | None]]:
            async with semaphore:
                try:
                    stats = await engine_get(config, ctx, f"/containers/{entry['Id']}/stats", params={"stream": "false"})
                except AdapterError:
                    return entry["Id"], (None, None, None)
            used, limit = memory_used(stats)
            return entry["Id"], (cpu_percent(stats), used, limit)

        results = await asyncio.gather(*(one(c) for c in running))
        return dict(results)

    @staticmethod
    def _actions_for(state: str, container_id: str, *, include_update: bool = False) -> list[dict[str, Any]]:
        if state == "running":
            names = ("restart", "stop", "pause")
        elif state == "paused":
            names = ("unpause", "stop")
        else:
            names = ("start",)
        actions = []
        for name in names:
            action = CONTAINER_ACTIONS[name].model_copy()
            action.params = {"id": container_id}
            actions.append(action.model_dump())
        if include_update:
            # Offered on every container row, whatever its state. The update
            # workflow itself refuses containers owned by Unraid and refuses
            # anything the card did not offer.
            update = UPDATE_ACTION.model_copy()
            update.params = {"id": container_id}
            actions.append(update.model_dump())
        return actions

    async def things(self, config: dict[str, Any], ctx: Context) -> dict[str, Any] | None:
        address = str(config.get("host") or DEFAULT_HOST).strip()
        # A socket is this machine; its address is not known from here.
        host = [] if address.startswith("unix://") else [urlsplit(address.replace("tcp://", "http://", 1)).hostname or ""]
        async with docker_client(config) as client:
            rows = (await client.get("/containers/json", params={"all": 1})).json()
        return {"host": [one for one in host if one], "things": [container_thing(row) for row in rows if isinstance(row, dict)]}

    async def container_log(self, config: dict[str, Any], ctx: Context, container: str, lines: int) -> list[str] | None:
        async with docker_client(config) as client:
            found = next((one for one in (await client.get("/containers/json", params={"all": 1})).json() if container_name(one) == container), None)
            if found is None:
                raise AdapterError(f"No container named {container!r} on this engine.", code="not_found")
            tty = bool(((await client.get(f"/containers/{found['Id']}/json")).json().get("Config") or {}).get("Tty"))
            raw = (await client.get(f"/containers/{found['Id']}/logs", params={"stdout": 1, "stderr": 1, "timestamps": 1, "tail": lines})).content
        return log_lines(raw, tty)[-lines:]

    async def action(self, widget_kind: str, action_id: str, params: dict[str, Any], config: dict[str, Any],
                     options: dict[str, Any], ctx: Context) -> str:
        if action_id != "update" and action_id not in CONTAINER_ACTIONS:
            raise AdapterError("Unknown container action.", code="no_such_action")
        container_id = str(params.get("id") or "")
        if not container_id:
            raise AdapterError("No container was named.", code="missing_param")
        container_id = path_segment(container_id, "The container")
        if action_id == "update":
            # The whole update/recreate workflow lives in the service, so no
            # Docker API path, image reference, config, volume or name comes
            # from the browser: the request named only the offered container.
            from ..services import docker_updates

            return await docker_updates.update_container(config, ctx, container_id)
        await engine_post(config, ctx, f"/containers/{container_id}/{action_id}")
        return f"Container {action_id} sent."

    def demo(self, widget_kind: str, options: dict[str, Any], tick: int) -> WidgetData:
        if widget_kind == "container":
            return containers_one.demo_card(str(options.get("which") or "nexview"), tick)
        names = ["radarr", "sonarr", "jellyfin", "nexview", "sabnzbd", "pihole", "traefik", "postgres", "uptime-kuma", "nexmail"]
        if widget_kind == "logs":
            return WidgetData(meta={"container": options.get("container") or "radarr", "lines": 200})
        items = []
        running = 0
        unhealthy = {"jellyfin": "unhealthy", "pihole": "starting"}
        updates = {"sonarr", "traefik"}
        for index, name in enumerate(names):
            down = name == "sabnzbd" and fake.flicker("sab-down", tick, 0.6)
            state = "exited" if down else "running"
            cpu = fake.walk(f"cpu-{name}", tick, 0.2, 18 if name != "jellyfin" else 65)
            mem = fake.walk(f"mem-{name}", tick, 60, 900) * 1024 * 1024
            if state == "running":
                running += 1
                health: str | None = unhealthy.get(name, "healthy")
                update_available: bool | None = name in updates
            else:
                health = None
                update_available = None
            if state != "running":
                item_status = "bad"
                subtitle = "Exited (1) 4 minutes ago"
            elif health == "unhealthy" or update_available is True:
                item_status = "warn"
                subtitle = f"Up 3 days ({health})"
            elif health == "starting":
                item_status = "unknown"
                subtitle = f"Up 3 days ({health})"
            else:
                item_status = "ok"
                subtitle = f"Up 3 days ({health})"
            items.append({
                "id": f"{index:012x}", "title": name, "subtitle": subtitle,
                "image": f"ghcr.io/example/{name}:latest", "image_id": f"sha256:{index:064x}",
                "health": health, "update_available": update_available,
                "status": item_status, "state": state,
                # The demo names are all known logos; no index is asked for them.
                "icon": {"pihole": "pi-hole"}.get(name, name), "icon_dot": True,
                "cpu": cpu if state == "running" else None, "memory": human_bytes(mem) if state == "running" else "",
                "memory_percent": percent(mem, 4 * 1024 ** 3) if state == "running" else 0,
                "value": f"{cpu:.0f}%" if state == "running" else "",
                "actions": self._actions_for(state, f"{index:012x}", include_update=True),
            })
        if widget_kind == "summary":
            stopped = len(names) - running
            return WidgetData(
                status="warn" if stopped else "ok",
                primary={"label": "Running", "value": running, "unit": f"/ {len(names)}"},
                secondary=[{"label": "Stopped", "value": stopped},
                           {"label": "Version", "value": "27.1.0 · API 1.47"}],
                meta={"ring": ring_of(("Running", running), ("Stopped", stopped)),
                      "engine_version": "27.1.0", "api_version": "1.47"},
                metrics={"running": float(running)},
            )
        if widget_kind == "load":
            cpu = round(sum(i["cpu"] or 0 for i in items), 1)
            memory = sum(fake.walk(f"mem-{n}", tick, 60, 900) for n in names)
            return WidgetData(
                primary={"label": "CPU", "value": cpu, "unit": "%", "share": False},
                secondary=[{"label": "Memory", "value": f"{memory / 1024:.1f} GB", "metric": "memory"}, {"label": "Containers", "value": running}],
                metrics={"cpu": cpu, "memory": memory},
                meta={"cpu_unit": "%", "memory_unit": "MB"},
            )
        return WidgetData(
            status="warn" if running < len(names) else "ok",
            items=items,
            secondary=[{"label": "Running", "value": running}, {"label": "Stopped", "value": len(names) - running}],
            metrics={"running": float(running)},
        )


ADAPTER = DockerAdapter()
