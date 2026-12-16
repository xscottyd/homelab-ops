"""Mediated one-container Docker update/recreate (Packets P6.4 and P6.5).

Only :meth:`DockerAdapter.action` calls this for the ``update`` action. Nothing
from the browser is used except the container id/name the card last offered;
the image reference, config, labels, mounts, networks, name and temporary
names all come from the engine's own inspect of that container. There is no
raw Docker API path, image, volume or config parameter.

Engine calls, in order (all through ``adapters.docker``'s helpers so they share
the same transport, TLS settings and error mapping):

1. ``GET /containers/{id}/json`` - inspect the container. Missing -> ``not_found``.
   A container carrying ``net.unraid.docker.managed`` (any non-empty value other
   than false/0/no) is refused with ``managed_elsewhere``: Unraid's Docker
   Manager owns it and must update it from the Unraid dashboard/API instead
   (the dashboard's Unraid integration offers ``updateContainer``). Compose
   labels are *not* refused; they are copied verbatim so ownership survives.
2. ``GET /images/json`` and ``GET /distribution/{image}/json`` - compare the
   local ``RepoDigests`` for the container's image with the registry digest.
   When the registry digest is already among the local digests the update
   returns "already up to date" with no pull and no container changes.
3. ``GET /images/{old-image-id}/json`` - pre-pull image config/platform.
4. ``POST /images/create?fromImage=<repo>&tag=<tag>`` - pull the exact image
   reference the container already uses (from ``Config.Image``).
5. ``GET /images/{reference}/json`` - post-pull image config/platform. The new
   image must report an operating system and architecture compatible with the
   old image, else ``incompatible_image``. Its own Config (Entrypoint, Cmd,
   ExposedPorts, ...) is *not* applied: the replacement always runs with the
   old container's config and the new image's layers.
6. ``POST /containers/create?name=<name>-homelab-ops-new-<short>`` - create the
   replacement under a temporary name with the old container's safe Config
   (Image kept as the same reference; Env, Cmd, Entrypoint, Labels,
   ExposedPorts, WorkingDir, User, Healthcheck, StopSignal, StopTimeout),
   HostConfig (Binds, PortBindings, RestartPolicy, NetworkMode, Devices,
   CapAdd/CapDrop, ReadonlyRootfs, Tmpfs, Mounts, ExtraHosts, LogConfig,
   Ulimits and Memory/CPU limits as present) and NetworkingConfig endpoints for
   the same networks with the same aliases. Privileged/other fields are not
   copied. Binds are not pre-checked; Docker's create refusal is reported and
   the old container is left untouched.
7. Cut over: ``POST /containers/{old}/stop?t=<STOP_TIMEOUT>``,
   ``POST /containers/{old}/rename?name=<name>-homelab-ops-old-<short>``,
   ``POST /containers/{new}/rename?name=<original>``,
   ``POST /containers/{new}/start``. The old container is kept stopped for
   rollback (never deleted by this workflow).
8. Health check: bounded polling of ``GET /containers/{new}/json``. With a
   Healthcheck wait for ``healthy`` (poll every 2 s, cap 30 s); without one
   wait a short settle and require ``State.Running`` true. ``unhealthy``,
   ``exited``, ``dead``, ``restarting`` or a timeout fail the update.

Rollback: on any failure after the old container was stopped, the new
container is removed (``DELETE /containers/{new}?force=1``), the old one is
renamed back and started, and its running state is verified. A successful
rollback raises ``rolled_back``; a failed rollback raises ``rollback_failed``
with what state each container is left in. A failure before the old container
was stopped only removes the replacement (or nothing, when create failed).
"""

from __future__ import annotations

import asyncio
import copy
import secrets
import time
from typing import Any
from urllib.parse import quote

from ..adapters import docker as engine
from ..adapters.base import AdapterError, Context, path_segment

#: Grace period Docker gives the old container to stop (seconds).
STOP_TIMEOUT = 15
#: How long the new container has to become healthy/running.
HEALTH_TIMEOUT = 30.0
#: How often the new container is inspected while waiting for health.
HEALTH_POLL = 2.0
#: Settle before inspecting a replacement that has no healthcheck.
SETTLE_SECONDS = 2.0

#: Unraid's Docker Manager marker label. A non-empty value (other than an
#: explicit false/0/no) means the container belongs to Unraid and must not be
#: recreated behind its back.
UNRAID_MANAGED_LABEL = "net.unraid.docker.managed"
_FALSEY = frozenset({"", "false", "0", "no", "none"})

_CONFIG_FIELDS = (
    "Env", "Cmd", "Entrypoint", "Labels", "ExposedPorts", "WorkingDir",
    "User", "Healthcheck", "StopSignal", "StopTimeout",
)
_HOST_FIELDS = (
    "Binds", "PortBindings", "RestartPolicy", "NetworkMode", "Devices",
    "CapAdd", "CapDrop", "ReadonlyRootfs", "Tmpfs", "Mounts", "ExtraHosts",
    "LogConfig", "Ulimits", "Memory", "MemorySwap", "MemoryReservation",
    "NanoCpus", "CpuShares", "CpuPeriod", "CpuQuota", "CpuRealtimePeriod",
    "CpuRealtimeRuntime", "CpusetCpus", "CpusetMems", "PidsLimit",
)
_NEW_SUFFIX = "-homelab-ops-new-"
_OLD_SUFFIX = "-homelab-ops-old-"

_now = time.monotonic
_sleep = asyncio.sleep


class _HealthFailed(Exception):
    """Internal failure after cutover, carrying a readable reason."""


def _image_inspect_path(reference: str) -> str:
    return f"/images/{quote(reference, safe='/:@')}/json"


def _is_unraid_managed(labels: Any) -> bool:
    """Whether the container's labels say Unraid's Docker Manager owns it."""
    if not isinstance(labels, dict):
        return False
    if UNRAID_MANAGED_LABEL not in labels:
        return False
    value = labels.get(UNRAID_MANAGED_LABEL)
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in _FALSEY


def _split_reference(reference: str) -> tuple[str, str]:
    """Repository and tag/digest for Docker's pull endpoint."""
    if "@" in reference:
        base, digest = reference.split("@", 1)
        head, sep, tail = base.rpartition("/")
        if ":" in tail:
            tail = tail.split(":", 1)[0]
            base = f"{head}/{tail}" if sep else tail
        return base, digest
    head, sep, tail = reference.rpartition("/")
    if ":" in tail:
        repo, tag = tail.rsplit(":", 1)
        return (f"{head}/{repo}" if sep else repo), tag
    return reference, "latest"


def _pull_params(reference: str) -> dict[str, str]:
    repo, tag = _split_reference(reference)
    return {"fromImage": repo, "tag": tag}


def _pull_error(answer: Any) -> str:
    """The engine's error inside a HTTP-200 pull progress stream, if any."""
    entries = answer if isinstance(answer, list) else [answer]
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        detail = entry.get("errorDetail")
        if isinstance(detail, dict) and str(detail.get("message") or "").strip():
            return str(detail["message"]).strip()
        error = str(entry.get("error") or "").strip()
        if error:
            return error
    return ""


def _platform(image: Any) -> tuple[str, str]:
    if not isinstance(image, dict):
        return "", ""
    return (
        str(image.get("Os") or image.get("os") or "").strip().lower(),
        str(image.get("Architecture") or image.get("architecture") or "").strip().lower(),
    )


def _check_platform(old_image: Any, new_image: Any, reference: str, name: str) -> None:
    new_os, new_arch = _platform(new_image)
    if not new_os or not new_arch:
        raise AdapterError(
            f"The updated image {reference} does not report an operating system and architecture; refusing to replace {name}.",
            code="incompatible_image",
            hint="The registry answer or the local image inspect is incomplete. Nothing was stopped.",
        )
    old_os, old_arch = _platform(old_image)
    if old_os and old_arch and (old_os, old_arch) != (new_os, new_arch):
        raise AdapterError(
            f"The updated image {reference} is {new_os}/{new_arch}, incompatible with the {old_os}/{old_arch} of {name}; refusing to replace it.",
            code="incompatible_image",
            hint="Nothing was stopped. Check the image tag on the registry.",
        )


def _create_payload(inspect: dict[str, Any], reference: str) -> tuple[dict[str, Any], str]:
    """The replacement's create body and the original container name."""
    raw_config = inspect.get("Config")
    old_config = raw_config if isinstance(raw_config, dict) else {}
    new_config: dict[str, Any] = {"Image": reference}
    for key in _CONFIG_FIELDS:
        if key in old_config and old_config[key] is not None:
            new_config[key] = copy.deepcopy(old_config[key])

    raw_host = inspect.get("HostConfig")
    old_host = raw_host if isinstance(raw_host, dict) else {}
    new_host: dict[str, Any] = {}
    for key in _HOST_FIELDS:
        if key in old_host and old_host[key] is not None:
            new_host[key] = copy.deepcopy(old_host[key])

    raw_networks = (inspect.get("NetworkSettings") or {}).get("Networks")
    endpoints: dict[str, dict[str, Any]] = {}
    if isinstance(raw_networks, dict):
        for network_name, settings in raw_networks.items():
            if not isinstance(network_name, str) or not network_name:
                continue
            if not isinstance(settings, dict):
                settings = {}
            endpoint: dict[str, Any] = {}
            aliases = settings.get("Aliases")
            if isinstance(aliases, list) and aliases:
                endpoint["Aliases"] = copy.deepcopy(aliases)
            ipam = settings.get("IPAMConfig")
            if isinstance(ipam, dict) and ipam:
                endpoint["IPAMConfig"] = copy.deepcopy(ipam)
            endpoints[network_name] = endpoint

    body: dict[str, Any] = {"Config": new_config, "HostConfig": new_host}
    if endpoints:
        body["NetworkingConfig"] = {"EndpointsConfig": endpoints}

    name = str(inspect.get("Name") or "").lstrip("/").strip()
    if not name:
        raise AdapterError("The container has no usable name.", code="action_failed")
    name = path_segment(name, "The container name")
    return body, name


def _has_healthcheck(old_config: dict[str, Any]) -> bool:
    healthcheck = old_config.get("Healthcheck")
    if not isinstance(healthcheck, dict) or not healthcheck:
        return False
    test = healthcheck.get("Test")
    if isinstance(test, list) and test:
        return not (len(test) == 1 and str(test[0]).strip().upper() == "NONE")
    return bool(test) or any(key not in ("Test",) for key in healthcheck)


def _running(state: dict[str, Any]) -> bool:
    status = str(state.get("Status") or "").lower()
    if status in ("exited", "dead", "restarting"):
        return False
    return state.get("Running") is True or status == "running"


async def _wait_for_health(
    config: dict[str, Any], ctx: Context, new_id: str, *, has_healthcheck: bool,
    timeout: float | None = None,
) -> None:
    """Wait, bounded, for the replacement to be healthy or stably running."""
    limit = HEALTH_TIMEOUT if timeout is None else timeout
    deadline = _now() + limit
    if not has_healthcheck:
        await _sleep(SETTLE_SECONDS)
    while True:
        try:
            info = await engine.engine_get(config, ctx, f"/containers/{new_id}/json")
        except AdapterError as failure:
            raise _HealthFailed(f"the new container could not be inspected ({failure.message})") from failure
        raw_state = info.get("State") if isinstance(info, dict) else {}
        state = raw_state if isinstance(raw_state, dict) else {}
        status = str(state.get("Status") or "").lower()
        health = ""
        raw_health = state.get("Health")
        if isinstance(raw_health, dict):
            health = str(raw_health.get("Status") or "").lower()

        if status in ("exited", "dead", "restarting"):
            raise _HealthFailed(f"the new container is {status}")
        if has_healthcheck:
            if health == "unhealthy":
                raise _HealthFailed("the new container reported unhealthy")
            if health == "healthy" and _running(state):
                return
        elif _running(state):
            return

        if _now() >= deadline:
            if has_healthcheck:
                raise _HealthFailed(
                    f"the new container did not become healthy within {int(limit)} seconds "
                    f"(health: {health or 'unknown'}, status: {status or 'unknown'})"
                )
            raise _HealthFailed(
                f"the new container did not reach running within {int(limit)} seconds "
                f"(status: {status or 'unknown'})"
            )
        await _sleep(HEALTH_POLL)


async def _remove(config: dict[str, Any], ctx: Context, container_id: str) -> None:
    await engine.engine_delete(config, ctx, f"/containers/{container_id}", params={"force": 1})


async def _discard_before_stop(
    config: dict[str, Any], ctx: Context, *, new_id: str, new_name: str, name: str, failure: Exception,
) -> None:
    """Remove a just-created replacement when the cutover never stopped the old container."""
    message = failure.message if isinstance(failure, AdapterError) else str(failure)
    code = failure.code if isinstance(failure, AdapterError) else "action_failed"
    hint = failure.hint if isinstance(failure, AdapterError) else ""
    try:
        await _remove(config, ctx, new_id)
    except AdapterError as cleanup:
        raise AdapterError(
            f"Update of {name} failed before stopping the old container ({message}), and the replacement "
            f"{new_name} could not be removed ({cleanup.message}). The old container was not stopped.",
            code="rollback_failed",
            hint="Inspect the replacement container in Docker before trying again.",
        ) from failure
    raise AdapterError(
        f"Update of {name} failed before stopping the old container: {message}",
        code=code,
        hint=hint,
    ) from failure


async def _rollback(
    config: dict[str, Any], ctx: Context, *, old_id: str, old_renamed: bool, old_name: str,
    new_id: str, new_name: str, name: str, failure: Exception,
) -> None:
    """Restore the old container after a cutover/health failure, or report rollback_failed."""
    reason = failure.message if isinstance(failure, AdapterError) else str(failure)
    problems: list[str] = []
    try:
        await _remove(config, ctx, new_id)
    except AdapterError as cleanup:
        problems.append(f"the replacement {new_id[:12]} ({new_name}) could not be removed: {cleanup.message}")
    if old_renamed:
        try:
            await engine.engine_post_json(config, ctx, f"/containers/{old_id}/rename", params={"name": name})
        except AdapterError as rename_failure:
            problems.append(f"the old container {old_id[:12]} could not be renamed back to {name}: {rename_failure.message}")
    try:
        await engine.engine_post_json(config, ctx, f"/containers/{old_id}/start")
    except AdapterError as start_failure:
        problems.append(f"the old container {old_id[:12]} could not be started: {start_failure.message}")
    try:
        old_info = await engine.engine_get(config, ctx, f"/containers/{old_id}/json")
        old_state = old_info.get("State") if isinstance(old_info, dict) else {}
        if not isinstance(old_state, dict) or not _running(old_state):
            status = str((old_state or {}).get("Status") or "unknown") if isinstance(old_state, dict) else "unknown"
            problems.append(f"the old container {old_id[:12]} is not running after rollback (state: {status})")
    except AdapterError as inspect_failure:
        problems.append(f"the old container {old_id[:12]} could not be verified after rollback: {inspect_failure.message}")

    if problems:
        old_label = old_name if old_renamed else name
        raise AdapterError(
            f"Update of {name} failed: {reason}. Rollback also failed: {'; '.join(problems)}. "
            f"Left in place: old container {old_id} (last known name {old_label}) and replacement "
            f"{new_id} (created as {new_name}).",
            code="rollback_failed",
            hint="Both containers may exist; inspect them in Docker before removing or starting anything.",
        ) from failure
    raise AdapterError(
        f"Update of {name} failed: {reason}. The previous container was restored as {name} and started.",
        code="rolled_back",
        hint="The replacement container was removed; the old container is running again.",
    ) from failure


async def update_container(config: dict[str, Any], ctx: Context, container: str) -> str:
    """Update one offered container to the latest image of the same reference, with rollback."""
    container_id = path_segment(container, "The container")
    try:
        inspect = await engine.engine_get(config, ctx, f"/containers/{container_id}/json")
    except AdapterError as failure:
        if failure.code == "not_found":
            raise AdapterError(
                f"There is no container called {container_id!r} on this engine.",
                code="not_found",
                hint="Refresh the card to read the current container list.",
            ) from failure
        raise
    if not isinstance(inspect, dict):
        raise AdapterError("The Docker engine answered the container inspect with an unexpected shape.", code="action_failed")

    old_id = str(inspect.get("Id") or "").strip()
    if not old_id:
        raise AdapterError("The Docker engine did not report the container id.", code="action_failed")
    old_id = path_segment(old_id, "The container id")
    raw_config = inspect.get("Config")
    old_config = raw_config if isinstance(raw_config, dict) else {}
    labels = old_config.get("Labels") if isinstance(old_config.get("Labels"), dict) else {}
    name = str(inspect.get("Name") or "").lstrip("/").strip() or container_id

    if _is_unraid_managed(labels):
        raise AdapterError(
            f"{name} is managed by Unraid; the generic Docker update was refused.",
            code="managed_elsewhere",
            hint="Update it from the Unraid dashboard (Docker tab), or through the Unraid integration's update action, so its template and labels stay owned by Unraid.",
        )

    reference = str(old_config.get("Image") or "").strip()
    if not reference:
        raise AdapterError(f"The container {name} does not name an image.", code="action_failed")

    body, name = _create_payload(inspect, reference)
    image_id = str(inspect.get("Image") or "").strip() or None

    # Already up to date: local RepoDigests for this exact image vs the registry.
    try:
        images = await engine.engine_get(config, ctx, "/images/json")
    except AdapterError:
        images = []
    if not isinstance(images, list):
        images = []
    local_digests = engine.local_image_digests(images, reference, image_id)
    remote_digest = await engine.registry_digest(config, ctx, reference)
    if remote_digest and local_digests and remote_digest in local_digests:
        return f"{name} is already up to date ({reference}); nothing was changed."

    old_image: dict[str, Any] = {}
    if image_id:
        try:
            inspected = await engine.engine_get(config, ctx, _image_inspect_path(image_id))
            if isinstance(inspected, dict):
                old_image = inspected
        except AdapterError:
            old_image = {}

    try:
        pulled = await engine.engine_post_json(config, ctx, "/images/create", params=_pull_params(reference))
    except AdapterError as failure:
        if failure.code == "unreachable":
            raise
        raise AdapterError(
            f"Pulling {reference} failed: {failure.message}",
            code="pull_failed",
            hint="The old container was not stopped and nothing was replaced.",
        ) from failure
    pull_problem = _pull_error(pulled)
    if pull_problem:
        raise AdapterError(
            f"Pulling {reference} failed: {pull_problem}",
            code="pull_failed",
            hint="The old container was not stopped and nothing was replaced.",
        )

    try:
        new_image = await engine.engine_get(config, ctx, _image_inspect_path(reference))
    except AdapterError as failure:
        raise AdapterError(
            f"The pulled image {reference} could not be inspected: {failure.message}",
            code="action_failed",
            hint="The old container was not stopped and nothing was replaced.",
        ) from failure
    _check_platform(old_image, new_image, reference, name)

    short = secrets.token_hex(3)
    new_name = f"{name}{_NEW_SUFFIX}{short}"
    old_name = f"{name}{_OLD_SUFFIX}{short}"

    try:
        created = await engine.engine_post_json(
            config, ctx, "/containers/create", params={"name": new_name}, json_body=body,
        )
    except AdapterError as failure:
        if failure.code == "unreachable":
            raise
        # 409 name collision or any other create refusal: the engine's message
        # is kept, and nothing has been stopped or created.
        raise AdapterError(
            f"Could not create the replacement container for {name}: {failure.message}",
            code="action_failed",
            hint="Nothing was stopped; the old container is untouched.",
        ) from failure
    new_id = str(created.get("Id") if isinstance(created, dict) else "").strip()
    if not new_id:
        raise AdapterError(
            f"The Docker engine did not return an id for the replacement container {new_name}.",
            code="action_failed",
            hint="The old container was not stopped.",
        )
    new_id = path_segment(new_id, "The new container id")

    old_stopped = False
    old_renamed = False
    try:
        await engine.engine_post_json(config, ctx, f"/containers/{old_id}/stop", params={"t": STOP_TIMEOUT})
        old_stopped = True
        await engine.engine_post_json(config, ctx, f"/containers/{old_id}/rename", params={"name": old_name})
        old_renamed = True
        await engine.engine_post_json(config, ctx, f"/containers/{new_id}/rename", params={"name": name})
        await engine.engine_post_json(config, ctx, f"/containers/{new_id}/start")
        await _wait_for_health(config, ctx, new_id, has_healthcheck=_has_healthcheck(old_config))
    except _HealthFailed as failure:
        await _rollback(
            config, ctx, old_id=old_id, old_renamed=old_renamed, old_name=old_name,
            new_id=new_id, new_name=new_name, name=name, failure=failure,
        )
    except AdapterError as failure:
        if not old_stopped:
            await _discard_before_stop(
                config, ctx, new_id=new_id, new_name=new_name, name=name, failure=failure,
            )
        else:
            await _rollback(
                config, ctx, old_id=old_id, old_renamed=old_renamed, old_name=old_name,
                new_id=new_id, new_name=new_name, name=name, failure=failure,
            )

    return f"Updated {name}; the previous container is kept stopped as {old_name}."
