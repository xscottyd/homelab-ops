"""Guarded one-container Docker update/recreate (P6.4) and ownership rules (P6.5).

All engine traffic goes through httpx.MockTransport; no live Docker engine is
contacted.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.adapters import docker as docker_module
from app.adapters.base import AdapterError, Context, WidgetData
from app.adapters.docker import DOCKER_CONTROL_ACTIONS, DockerAdapter
from app.db import db_session
from app.models import ActionJob
from app.services import action_security, docker_updates
from app.services import collector as collector_module
from app.services.collector import collector
from app.services.state import live

from .conftest import ADMIN, CSRF, setup_admin

CONFIG = {"host": "unix:///var/run/docker.sock"}
OLD_ID = "a" * 64
NEW_ID = "b" * 64
OLD_IMAGE_ID = "sha256:" + "1" * 64
NEW_IMAGE_ID = "sha256:" + "2" * 64
REFERENCE = "ghcr.io/example/app:1.0"
REPO = "ghcr.io/example/app"
TAG = "1.0"
OLD_DIGEST = "sha256:old"
NEW_DIGEST = "sha256:new"


def _container(**overrides: Any) -> dict[str, Any]:
    labels = {
        "com.docker.compose.project": "media",
        "com.docker.compose.service": "web",
        "com.docker.compose.config-hash": "abcdef0123456789",
        "org.example.owner": "keep-me",
    }
    config = {
        "Image": REFERENCE,
        "Env": ["TZ=Europe/Berlin", "PUID=99"],
        "Cmd": ["serve", "--port", "8080"],
        "Entrypoint": ["/bin/app"],
        "Labels": labels,
        "ExposedPorts": {"8080/tcp": {}},
        "WorkingDir": "/app",
        "User": "1000:1000",
        "Healthcheck": {
            "Test": ["CMD", "curl", "-f", "http://localhost:8080/health"],
            "Interval": 2_000_000_000,
            "Timeout": 1_000_000_000,
            "Retries": 3,
            "StartPeriod": 0,
        },
        "StopSignal": "SIGTERM",
        "StopTimeout": 10,
        # Not in the safe copy list: must not be sent to the replacement.
        "Hostname": "custom-hostname",
        "Tty": True,
    }
    host = {
        "Binds": ["/mnt/user/appdata/web:/config:rw", "/mnt/media:/media:ro"],
        "PortBindings": {"8080/tcp": [{"HostIp": "", "HostPort": "8080"}]},
        "RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0},
        "NetworkMode": "bridge",
        "Devices": [{"PathOnHost": "/dev/dri", "PathInContainer": "/dev/dri", "CgroupPermissions": "rwm"}],
        "CapAdd": ["NET_ADMIN"],
        "CapDrop": ["NET_RAW"],
        "ReadonlyRootfs": False,
        "Tmpfs": {"/tmp": "rw"},
        "Mounts": [{"Type": "volume", "Source": "webdata", "Target": "/data"}],
        "ExtraHosts": ["host.docker.internal:host-gateway"],
        "LogConfig": {"Type": "json-file", "Config": {"max-size": "10m"}},
        "Ulimits": [{"Name": "nofile", "Soft": 1024, "Hard": 2048}],
        "Memory": 536_870_912,
        "MemorySwap": 1_073_741_824,
        "NanoCpus": 500_000_000,
        "CpuShares": 512,
        "PidsLimit": 256,
        # Not in the safe copy list.
        "Privileged": True,
    }
    networks = {
        "bridge": {"Aliases": ["web", "web-alias"], "IPAMConfig": None},
        "media": {"Aliases": ["web"], "IPAMConfig": None},
    }
    base = {
        "Id": OLD_ID,
        "Name": "/web",
        "Image": OLD_IMAGE_ID,
        "Config": config,
        "HostConfig": host,
        "NetworkSettings": {"Networks": networks},
        "State": {"Running": True, "Status": "running", "Health": {"Status": "healthy"}},
    }
    base.update(overrides)
    return base


class Engine:
    """A mocked Docker Engine API that records every call and serves update responses."""

    def __init__(
        self,
        *,
        container: dict[str, Any] | None = None,
        remote_digest: str | None = NEW_DIGEST,
        old_image: dict[str, Any] | None = None,
        new_image: dict[str, Any] | None = None,
        pull_status: int = 200,
        pull_message: str = "pull access denied",
        pull_stream_error: str = "",
        create_status: int = 201,
        create_message: str = "engine refused create",
        health_states: list[dict[str, Any]] | None = None,
        rollback_delete_status: int = 204,
        rollback_delete_message: str = "remove failed",
        rollback_start_status: int = 204,
        old_running_final: bool = True,
    ) -> None:
        self.container = container or _container()
        self.remote_digest = remote_digest
        self.old_image = old_image if old_image is not None else {
            "Id": OLD_IMAGE_ID, "Os": "linux", "Architecture": "amd64",
            "Config": {"Entrypoint": ["/old"], "Cmd": ["old"], "ExposedPorts": {"8080/tcp": {}}},
        }
        self.new_image = new_image if new_image is not None else {
            "Id": NEW_IMAGE_ID, "Os": "linux", "Architecture": "amd64",
            "Config": {"Entrypoint": ["/new"], "Cmd": ["new"], "ExposedPorts": {"9090/tcp": {}}},
        }
        self.pull_status = pull_status
        self.pull_message = pull_message
        self.pull_stream_error = pull_stream_error
        self.create_status = create_status
        self.create_message = create_message
        self.health_states = health_states or [
            {"Running": True, "Status": "running", "Health": {"Status": "healthy"}},
        ]
        self.rollback_delete_status = rollback_delete_status
        self.rollback_delete_message = rollback_delete_message
        self.rollback_start_status = rollback_start_status
        self.old_running_final = old_running_final
        self.calls: list[tuple[str, str, dict[str, str]]] = []
        self.create_body: dict[str, Any] | None = None
        self.create_name = ""
        self._health_index = 0
        self._old_inspects = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = request.method
        path = request.url.path
        params = dict(request.url.params)
        self.calls.append((method, path, params))

        if method == "GET" and path == f"/containers/{OLD_ID}/json":
            self._old_inspects += 1
            if self._old_inspects == 1:
                return httpx.Response(200, json=self.container)
            state = {"Running": self.old_running_final, "Status": "running" if self.old_running_final else "exited"}
            return httpx.Response(200, json={"Id": OLD_ID, "State": state})
        if method == "GET" and path == f"/containers/{NEW_ID}/json":
            state = self.health_states[min(self._health_index, len(self.health_states) - 1)]
            self._health_index += 1
            return httpx.Response(200, json={"Id": NEW_ID, "State": state})
        if method == "GET" and path == "/images/json":
            return httpx.Response(200, json=[{
                "Id": OLD_IMAGE_ID,
                "RepoTags": [REFERENCE],
                "RepoDigests": [f"{REPO}@{OLD_DIGEST}"],
            }])
        if method == "GET" and path.startswith("/distribution/"):
            if self.remote_digest is None:
                return httpx.Response(404, json={"message": "No such image"})
            return httpx.Response(200, json={"Descriptor": {"Digest": self.remote_digest}})
        if method == "GET" and path == f"/images/{OLD_IMAGE_ID}/json":
            return httpx.Response(200, json=self.old_image)
        if method == "GET" and path == f"/images/{REFERENCE}/json":
            return httpx.Response(200, json=self.new_image)
        if method == "POST" and path == "/images/create":
            if self.pull_status >= 400:
                return httpx.Response(self.pull_status, json={"message": self.pull_message})
            if self.pull_stream_error:
                line = {"errorDetail": {"message": self.pull_stream_error}, "error": self.pull_stream_error}
                return httpx.Response(200, text=json.dumps(line) + "\n")
            lines = [
                {"status": f"Pulling from {REPO}", "id": TAG},
                {"status": "Status: Downloaded newer image"},
            ]
            return httpx.Response(200, text="\n".join(json.dumps(one) for one in lines) + "\n")
        if method == "POST" and path == "/containers/create":
            if self.create_status >= 400:
                return httpx.Response(self.create_status, json={"message": self.create_message})
            self.create_name = params.get("name", "")
            self.create_body = json.loads(request.content or b"{}")
            return httpx.Response(201, json={"Id": NEW_ID, "Warnings": []})
        if method == "POST" and path == f"/containers/{OLD_ID}/stop":
            return httpx.Response(204)
        if method == "POST" and path == f"/containers/{OLD_ID}/rename":
            return httpx.Response(204)
        if method == "POST" and path == f"/containers/{NEW_ID}/rename":
            return httpx.Response(204)
        if method == "POST" and path == f"/containers/{NEW_ID}/start":
            return httpx.Response(204)
        if method == "DELETE" and path == f"/containers/{NEW_ID}":
            if self.rollback_delete_status >= 400:
                return httpx.Response(self.rollback_delete_status, json={"message": self.rollback_delete_message})
            return httpx.Response(204)
        if method == "POST" and path == f"/containers/{OLD_ID}/start":
            if self.rollback_start_status >= 400:
                return httpx.Response(self.rollback_start_status, json={"message": "start failed"})
            return httpx.Response(204)
        return httpx.Response(404, json={"message": f"unexpected {method} {path}"})


@pytest.fixture
def ctx() -> Context:
    return Context(httpx.AsyncClient(), integration_id=1, widget_id=1, cache={})


def install(monkeypatch: pytest.MonkeyPatch, engine: Engine) -> Engine:
    monkeypatch.setattr(
        docker_module,
        "docker_client",
        lambda config: httpx.AsyncClient(transport=httpx.MockTransport(engine.handler), base_url="http://docker"),
    )
    return engine


def _mutating(engine: Engine) -> list[tuple[str, str, dict[str, str]]]:
    return [call for call in engine.calls if call[0] != "GET"]


@pytest.fixture
def fake_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [0.0]

    def current() -> float:
        return now[0]

    async def sleep(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(docker_updates, "_now", current)
    monkeypatch.setattr(docker_updates, "_sleep", sleep)
    return now


# ---------------------------------------------------------------------------
# Happy path: exact call sequence and copied configuration
# ---------------------------------------------------------------------------


async def test_happy_path_runs_exact_sequence_and_copies_safe_config(
    monkeypatch: pytest.MonkeyPatch, ctx: Context,
) -> None:
    engine = install(monkeypatch, Engine())

    message = await DockerAdapter().action("containers", "update", {"id": OLD_ID}, CONFIG, {}, ctx)

    assert len(engine.calls) == 12
    create_call = engine.calls[6]
    assert create_call[0] == "POST" and create_call[1] == "/containers/create"
    new_name = create_call[2]["name"]
    assert new_name.startswith("web-homelab-ops-new-") and len(new_name.split("-")[-1]) == 6
    short = new_name.removeprefix("web-homelab-ops-new-")
    old_name = f"web-homelab-ops-old-{short}"
    assert engine.calls == [
        ("GET", f"/containers/{OLD_ID}/json", {}),
        ("GET", "/images/json", {}),
        ("GET", f"/distribution/{REFERENCE}/json", {}),
        ("GET", f"/images/{OLD_IMAGE_ID}/json", {}),
        ("POST", "/images/create", {"fromImage": REPO, "tag": TAG}),
        ("GET", f"/images/{REFERENCE}/json", {}),
        ("POST", "/containers/create", {"name": new_name}),
        ("POST", f"/containers/{OLD_ID}/stop", {"t": str(docker_updates.STOP_TIMEOUT)}),
        ("POST", f"/containers/{OLD_ID}/rename", {"name": old_name}),
        ("POST", f"/containers/{NEW_ID}/rename", {"name": "web"}),
        ("POST", f"/containers/{NEW_ID}/start", {}),
        ("GET", f"/containers/{NEW_ID}/json", {}),
    ]
    assert message == f"Updated web; the previous container is kept stopped as {old_name}."

    body = engine.create_body
    assert body is not None
    old = _container()
    config = body["Config"]
    assert config["Image"] == REFERENCE, "the replacement uses the same image reference"
    for key in ("Env", "Cmd", "Entrypoint", "Labels", "ExposedPorts", "WorkingDir",
                "User", "Healthcheck", "StopSignal", "StopTimeout"):
        assert config[key] == old["Config"][key], key
    assert config["Labels"]["com.docker.compose.project"] == "media"
    assert config["Labels"]["com.docker.compose.service"] == "web"
    assert config["Labels"]["com.docker.compose.config-hash"] == "abcdef0123456789"
    assert "Hostname" not in config and "Tty" not in config

    host = body["HostConfig"]
    for key in ("Binds", "PortBindings", "RestartPolicy", "NetworkMode", "Devices", "CapAdd",
                "CapDrop", "ReadonlyRootfs", "Tmpfs", "Mounts", "ExtraHosts", "LogConfig",
                "Ulimits", "Memory", "MemorySwap", "NanoCpus", "CpuShares", "PidsLimit"):
        assert host[key] == old["HostConfig"][key], key
    assert host["Binds"] == ["/mnt/user/appdata/web:/config:rw", "/mnt/media:/media:ro"]
    assert "Privileged" not in host

    assert body["NetworkingConfig"] == {"EndpointsConfig": {
        "bridge": {"Aliases": ["web", "web-alias"]},
        "media": {"Aliases": ["web"]},
    }}
    # The new image's changed Entrypoint/Cmd/ExposedPorts are not applied: the
    # replacement keeps the old container's config and gets the new image layers.
    assert config["Entrypoint"] == ["/bin/app"]
    assert config["Cmd"] == ["serve", "--port", "8080"]
    assert config["ExposedPorts"] == {"8080/tcp": {}}


async def test_health_polls_until_healthy(
    monkeypatch: pytest.MonkeyPatch, ctx: Context,
) -> None:
    engine = install(monkeypatch, Engine(health_states=[
        {"Running": True, "Status": "running", "Health": {"Status": "starting"}},
        {"Running": True, "Status": "running", "Health": {"Status": "healthy"}},
    ]))

    async def no_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(docker_updates, "_sleep", no_sleep)
    message = await DockerAdapter().action("containers", "update", {"id": OLD_ID}, CONFIG, {}, ctx)
    assert message.startswith("Updated web;")
    new_inspects = [call for call in engine.calls if call[1] == f"/containers/{NEW_ID}/json"]
    assert len(new_inspects) == 2


async def test_already_up_to_date_makes_no_container_changes(
    monkeypatch: pytest.MonkeyPatch, ctx: Context,
) -> None:
    engine = install(monkeypatch, Engine(remote_digest=OLD_DIGEST))

    message = await DockerAdapter().action("containers", "update", {"id": OLD_ID}, CONFIG, {}, ctx)

    assert "already up to date" in message.lower()
    assert engine.calls == [
        ("GET", f"/containers/{OLD_ID}/json", {}),
        ("GET", "/images/json", {}),
        ("GET", f"/distribution/{REFERENCE}/json", {}),
    ]
    assert _mutating(engine) == []


# ---------------------------------------------------------------------------
# Failures before cutover
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("status", "stream_error"), [(500, ""), (200, "manifest unknown")])
async def test_pull_failure_leaves_the_old_container_untouched(
    monkeypatch: pytest.MonkeyPatch, ctx: Context, status: int, stream_error: str,
) -> None:
    engine = install(monkeypatch, Engine(
        pull_status=status, pull_message="pull access denied for example/app", pull_stream_error=stream_error,
    ))

    with pytest.raises(AdapterError) as refused:
        await DockerAdapter().action("containers", "update", {"id": OLD_ID}, CONFIG, {}, ctx)

    assert refused.value.code == "pull_failed"
    assert "pull access denied for example/app" in refused.value.message or "manifest unknown" in refused.value.message
    assert not any(call[1] == "/containers/create" for call in engine.calls)
    assert not any(call[1].endswith("/stop") or call[1].endswith("/start") or call[0] == "DELETE" for call in engine.calls)


async def test_create_failure_stops_nothing_and_leaves_no_replacement(
    monkeypatch: pytest.MonkeyPatch, ctx: Context,
) -> None:
    engine = install(monkeypatch, Engine(
        create_status=500, create_message="invalid mount config for /mnt/missing: no such file or directory",
    ))

    with pytest.raises(AdapterError) as refused:
        await DockerAdapter().action("containers", "update", {"id": OLD_ID}, CONFIG, {}, ctx)

    assert "invalid mount config for /mnt/missing" in refused.value.message
    assert any(call[1] == "/containers/create" for call in engine.calls)
    assert not any(call[1].endswith("/stop") or call[1].endswith("/rename")
                   or call[1].endswith("/start") or call[0] == "DELETE" for call in engine.calls)


async def test_name_collision_on_create_is_refused_with_the_engine_message(
    monkeypatch: pytest.MonkeyPatch, ctx: Context,
) -> None:
    engine = install(monkeypatch, Engine(
        create_status=409, create_message="Conflict. The container name /web is already in use",
    ))

    with pytest.raises(AdapterError) as refused:
        await DockerAdapter().action("containers", "update", {"id": OLD_ID}, CONFIG, {}, ctx)

    assert "Conflict. The container name /web is already in use" in refused.value.message
    assert not any(call[1].endswith("/stop") or call[0] == "DELETE" for call in engine.calls)
    assert sum(1 for call in engine.calls if call[1] == "/containers/create") == 1


async def test_incompatible_platform_refuses_before_create(
    monkeypatch: pytest.MonkeyPatch, ctx: Context,
) -> None:
    engine = install(monkeypatch, Engine(new_image={
        "Id": NEW_IMAGE_ID, "Os": "linux", "Architecture": "arm64", "Config": {},
    }))

    with pytest.raises(AdapterError) as refused:
        await DockerAdapter().action("containers", "update", {"id": OLD_ID}, CONFIG, {}, ctx)

    assert refused.value.code == "incompatible_image"
    assert "linux/arm64" in refused.value.message
    assert not any(call[1] == "/containers/create" or call[1].endswith("/stop") for call in engine.calls)


# ---------------------------------------------------------------------------
# Rollback
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("health_state", [
    {"Running": True, "Status": "running", "Health": {"Status": "unhealthy"}},
    {"Running": False, "Status": "exited"},
])
async def test_unhealthy_or_exited_replacement_is_rolled_back(
    monkeypatch: pytest.MonkeyPatch, ctx: Context, health_state: dict[str, Any],
) -> None:
    engine = install(monkeypatch, Engine(health_states=[health_state]))

    with pytest.raises(AdapterError) as failed:
        await DockerAdapter().action("containers", "update", {"id": OLD_ID}, CONFIG, {}, ctx)

    assert failed.value.code == "rolled_back"
    assert "restored" in failed.value.message
    create_name = engine.create_name
    short = create_name.removeprefix("web-homelab-ops-new-")
    old_name = f"web-homelab-ops-old-{short}"
    tail = engine.calls[-4:]
    assert tail == [
        ("DELETE", f"/containers/{NEW_ID}", {"force": "1"}),
        ("POST", f"/containers/{OLD_ID}/rename", {"name": "web"}),
        ("POST", f"/containers/{OLD_ID}/start", {}),
        ("GET", f"/containers/{OLD_ID}/json", {}),
    ]
    assert any(call[1] == f"/containers/{OLD_ID}/rename" and call[2] == {"name": old_name}
               for call in engine.calls)


async def test_health_timeout_triggers_rollback(
    monkeypatch: pytest.MonkeyPatch, ctx: Context, fake_clock: list[float],
) -> None:
    monkeypatch.setattr(docker_updates, "HEALTH_TIMEOUT", 4.0)
    engine = install(monkeypatch, Engine(health_states=[
        {"Running": True, "Status": "running", "Health": {"Status": "starting"}},
    ]))

    with pytest.raises(AdapterError) as failed:
        await DockerAdapter().action("containers", "update", {"id": OLD_ID}, CONFIG, {}, ctx)

    assert failed.value.code == "rolled_back"
    assert "did not become healthy" in failed.value.message
    assert fake_clock[0] >= 4.0
    assert ("DELETE", f"/containers/{NEW_ID}", {"force": "1"}) in engine.calls
    assert ("POST", f"/containers/{OLD_ID}/start", {}) in engine.calls
    assert engine.calls[-1] == ("GET", f"/containers/{OLD_ID}/json", {})


async def test_rollback_failure_reports_rollback_failed_with_left_state(
    monkeypatch: pytest.MonkeyPatch, ctx: Context,
) -> None:
    engine = install(monkeypatch, Engine(
        health_states=[{"Running": False, "Status": "exited"}],
        rollback_delete_status=500,
        rollback_delete_message="removal already in progress",
    ))

    with pytest.raises(AdapterError) as failed:
        await DockerAdapter().action("containers", "update", {"id": OLD_ID}, CONFIG, {}, ctx)

    assert failed.value.code == "rollback_failed"
    message = failed.value.message
    assert "Rollback also failed" in message
    assert "removal already in progress" in message
    assert OLD_ID in message and NEW_ID in message
    assert "old container" in message and "replacement" in message
    assert failed.value.hint
    assert any(call[0] == "DELETE" for call in engine.calls)


# ---------------------------------------------------------------------------
# Refusals: managed elsewhere, unknown actions, bad targets
# ---------------------------------------------------------------------------


async def test_unraid_managed_container_is_refused_with_zero_mutating_calls(
    monkeypatch: pytest.MonkeyPatch, ctx: Context,
) -> None:
    container = _container()
    container["Config"]["Labels"]["net.unraid.docker.managed"] = "true"
    engine = install(monkeypatch, Engine(container=container))

    with pytest.raises(AdapterError) as refused:
        await DockerAdapter().action("containers", "update", {"id": OLD_ID}, CONFIG, {}, ctx)

    assert refused.value.code == "managed_elsewhere"
    assert "Unraid" in refused.value.message
    assert "Unraid" in refused.value.hint and "update" in refused.value.hint.lower()
    assert engine.calls == [("GET", f"/containers/{OLD_ID}/json", {})]
    assert _mutating(engine) == []


async def test_missing_container_is_not_found(monkeypatch: pytest.MonkeyPatch, ctx: Context) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "No such container"})

    monkeypatch.setattr(
        docker_module,
        "docker_client",
        lambda config: httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://docker"),
    )
    with pytest.raises(AdapterError) as refused:
        await DockerAdapter().action("containers", "update", {"id": "missing"}, CONFIG, {}, ctx)
    assert refused.value.code == "not_found"


async def test_unknown_action_and_traversal_target_are_refused_without_http(
    monkeypatch: pytest.MonkeyPatch, ctx: Context,
) -> None:
    engine = install(monkeypatch, Engine())
    with pytest.raises(AdapterError) as unknown:
        await DockerAdapter().action("containers", "remove", {"id": OLD_ID}, CONFIG, {}, ctx)
    assert unknown.value.code == "no_such_action"
    with pytest.raises(AdapterError) as traversal:
        await DockerAdapter().action("containers", "update", {"id": "../volumes/prune?x="}, CONFIG, {}, ctx)
    assert traversal.value.code == "bad_param"
    assert engine.calls == []


def test_registry_docker_actions_match_the_adapter_allowlist() -> None:
    assert set(action_security.REGISTRY["docker"]) == set(DOCKER_CONTROL_ACTIONS) == set(docker_module.CONTAINER_ACTIONS) | {"update"}
    entry = action_security.policy_for("docker", "update")
    assert entry is not None and entry.action == "update"
    assert entry.risk == action_security.RISK_DESTRUCTIVE
    assert entry.target_validator({"id": "abc123"}, {"id": "abc123"}) is True
    assert entry.target_validator({"id": "other"}, {"id": "abc123"}) is False


# ---------------------------------------------------------------------------
# Route path: step-up, idempotency key and an ActionJob
# ---------------------------------------------------------------------------


def _board(client: TestClient, name: str = "Wall") -> dict:
    answer = client.post("/api/v1/boards", json={"name": name}, headers=CSRF)
    assert answer.status_code == 201, answer.text
    return answer.json()


def _docker_card(client: TestClient) -> tuple[dict, dict, dict]:
    integration = client.post(
        "/api/v1/integrations",
        json={"kind": "docker", "name": "Host", "config": {}, "demo": False},
        headers=CSRF,
    )
    assert integration.status_code in (200, 201), integration.text
    board = _board(client)
    widget = client.post(
        f"/api/v1/pages/{board['pages'][0]['id']}/widgets",
        json={"kind": "docker.containers", "integration_id": integration.json()["id"]},
        headers=CSRF,
    )
    assert widget.status_code == 201, widget.text
    return integration.json(), board, widget.json()["widget"]


def _offer_update(widget_id: int) -> dict:
    params = {"id": OLD_ID}
    live.set(widget_id, WidgetData(items=[{
        "id": OLD_ID[:12], "title": "web", "subtitle": "Up 1 hour", "state": "running",
        "actions": [{
            "id": "update", "label": "Update", "icon": "download", "confirm": True,
            "danger": False, "params": params,
        }],
    }]))
    return params


def _step_up(client: TestClient, password: str = ADMIN["password"]) -> None:
    answer = client.post("/api/v1/auth/step-up", json={"password": password}, headers=CSRF)
    assert answer.status_code == 200, answer.text


def _post_update(client: TestClient, widget_id: int, params: dict, *, key: str | None = "update-key"):
    headers = {**CSRF}
    if key is not None:
        headers[action_security.IDEMPOTENCY_HEADER] = key
    return client.post(
        f"/api/v1/widgets/{widget_id}/actions/update",
        json={"params": params},
        headers=headers,
    )


@pytest.fixture
def quiet_collector(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(collector, "running", False)
    monkeypatch.setattr(collector_module, "spawn", lambda *args, **kwargs: None)


def test_update_route_needs_step_up_and_idempotency_and_records_a_job(
    client: TestClient, quiet_collector: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = setup_admin(client)
    integration, _board, widget = _docker_card(client)
    params = _offer_update(widget["id"])
    engine = install(monkeypatch, Engine())

    no_step_up = _post_update(client, widget["id"], params, key="update-key")
    assert no_step_up.status_code == 403, no_step_up.text
    assert no_step_up.json()["detail"]["code"] == "step_up_required"
    assert engine.calls == []

    _step_up(client)
    no_key = _post_update(client, widget["id"], params, key=None)
    assert no_key.status_code == 400, no_key.text
    assert no_key.json()["detail"]["code"] == "idempotency_key_required"
    assert engine.calls == []

    allowed = _post_update(client, widget["id"], params, key="update-key")
    assert allowed.status_code == 200, allowed.text
    body = allowed.json()
    assert body["ok"] is True and body["message"].startswith("Updated web;")
    job = body["job"]
    assert job["state"] == "succeeded"
    assert job["actor"] == "admin"
    assert job["user_id"] == admin["id"]
    assert job["action"] == "update"
    assert job["risk"] == action_security.RISK_DESTRUCTIVE
    assert json.loads(job["target"]) == {"id": OLD_ID}
    assert any(call[1] == "/containers/create" for call in engine.calls)

    with db_session() as db:
        rows = list(db.scalars(select(ActionJob)))
        assert len(rows) == 1
        assert rows[0].integration_id == integration["id"]
        assert rows[0].action == "update" and rows[0].state == "succeeded"


def test_route_refuses_an_update_for_a_container_the_card_did_not_offer(
    client: TestClient, quiet_collector: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_admin(client)
    _integration, _board, widget = _docker_card(client)
    _offer_update(widget["id"])
    _step_up(client)
    engine = install(monkeypatch, Engine())

    answer = _post_update(client, widget["id"], {"id": "c" * 64}, key="unoffered")
    assert answer.status_code == 400, answer.text
    assert answer.json()["detail"]["code"] == "target_not_bound"
    assert engine.calls == []
