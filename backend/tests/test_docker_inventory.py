"""Docker inventory fields against mocked engine answers. No live engine is contacted."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.adapters import docker as docker_module
from app.adapters import get_adapter
from app.adapters.base import AdapterError, Context, Unreachable
from app.adapters.docker import CONTAINER_ACTIONS, container_health, local_image_digests

FIXTURES = Path(__file__).parent / "fixtures" / "docker"
CONFIG = {"host": "unix:///var/run/docker.sock"}


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def ctx() -> Context:
    return Context(httpx.AsyncClient(), integration_id=1, widget_id=1, cache={})


def install(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    monkeypatch.setattr(
        docker_module,
        "docker_client",
        lambda config: httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://docker"),
    )


def _inventory_handler(paths: list[str]):
    containers = fixture("containers.json")
    images = fixture("images.json")
    version = fixture("version.json")
    updated = fixture("distribution_updated.json")
    current = fixture("distribution_current.json")
    no_digest = fixture("distribution_no_digest.json")

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        paths.append(path)
        if path == "/containers/json":
            return httpx.Response(200, json=containers)
        if path == "/images/json":
            return httpx.Response(200, json=images)
        if path == "/version":
            return httpx.Response(200, json=version)
        if path.startswith("/distribution/"):
            if "radarr" in path:
                return httpx.Response(200, json=updated)
            if "sonarr" in path:
                return httpx.Response(200, json=current)
            if "jellyfin" in path:
                return httpx.Response(404, json={"message": "No such image"})
            if "postgres" in path:
                return httpx.Response(500, json={"message": "registry unavailable"})
            if "sabnzbd" in path:
                return httpx.Response(200, json=no_digest)
        return httpx.Response(404, json={"message": "not found"})

    return handler


async def test_inventory_health_update_and_deduplicated_images(monkeypatch: pytest.MonkeyPatch, ctx: Context) -> None:
    paths: list[str] = []
    install(monkeypatch, _inventory_handler(paths))
    data = await get_adapter("docker").fetch("containers", CONFIG, {"stats": False, "show_stopped": True}, ctx)
    rows = {item["title"]: item for item in data.items}

    assert rows["radarr"]["image"] == "lscr.io/linuxserver/radarr:latest"
    assert rows["radarr"]["image_id"].startswith("sha256:aaaa")
    assert rows["radarr"]["health"] == "healthy"
    assert rows["radarr"]["update_available"] is True
    assert rows["radarr"]["status"] == "warn"
    assert rows["radarr"]["subtitle"] == "Up 6 days (healthy)"

    assert rows["sonarr"]["health"] == "unhealthy"
    assert rows["sonarr"]["update_available"] is False
    assert rows["sonarr"]["status"] == "warn"
    assert rows["sonarr-4k"]["health"] == "healthy"
    assert rows["sonarr-4k"]["update_available"] is False, "the duplicate image shares the one lookup"
    assert rows["sonarr-4k"]["status"] == "ok"

    assert rows["jellyfin"]["health"] == "starting"
    assert rows["jellyfin"]["update_available"] is None
    assert rows["jellyfin"]["status"] == "unknown"

    assert rows["postgres"]["health"] is None
    assert rows["postgres"]["update_available"] is None
    assert rows["postgres"]["status"] == "ok"

    assert rows["sabnzbd"]["health"] is None
    assert rows["sabnzbd"]["update_available"] is None
    assert rows["sabnzbd"]["status"] == "bad"

    distributions = [path for path in paths if path.startswith("/distribution/")]
    assert len(distributions) == 5, "one registry query per unique image, not per container"
    assert len(set(distributions)) == 5
    assert [path for path in paths if path == "/images/json"] == ["/images/json"]
    assert [path for path in paths if path == "/containers/json"] == ["/containers/json"]
    assert not any(path.startswith("/containers/") and path != "/containers/json" for path in paths), \
        "no per-container inspect or stats request in the inventory list"
    assert not any(path.endswith("/stats") for path in paths)


async def test_summary_surfaces_engine_version_and_keeps_existing_facts(monkeypatch: pytest.MonkeyPatch, ctx: Context) -> None:
    paths: list[str] = []
    install(monkeypatch, _inventory_handler(paths))
    summary = await get_adapter("docker").fetch("summary", CONFIG, {}, ctx)
    assert summary.primary == {"label": "Running", "value": 5, "unit": "/ 6"}
    assert summary.secondary == [
        {"label": "Stopped", "value": 1},
        {"label": "Version", "value": "27.1.0 · API 1.47"},
    ]
    assert summary.meta["engine_version"] == "27.1.0"
    assert summary.meta["api_version"] == "1.47"
    assert "ring" in summary.meta
    assert summary.metrics == {"running": 5.0}
    assert summary.status == "warn"


async def test_summary_without_api_version_or_failed_version_stays_honest(monkeypatch: pytest.MonkeyPatch, ctx: Context) -> None:
    def without_api(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/containers/json":
            return httpx.Response(200, json=fixture("containers.json"))
        if request.url.path == "/version":
            return httpx.Response(200, json={"Version": "27.1.0", "Os": "linux", "Arch": "amd64"})
        return httpx.Response(404)

    install(monkeypatch, without_api)
    summary = await get_adapter("docker").fetch("summary", CONFIG, {}, ctx)
    assert summary.secondary == [
        {"label": "Stopped", "value": 1},
        {"label": "Version", "value": "27.1.0"},
    ]
    assert summary.meta["engine_version"] == "27.1.0" and "api_version" not in summary.meta

    def broken_version(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/containers/json":
            return httpx.Response(200, json=fixture("containers.json"))
        if request.url.path == "/version":
            return httpx.Response(500, json={"message": "not available"})
        return httpx.Response(404)

    install(monkeypatch, broken_version)
    broken = await get_adapter("docker").fetch("summary", CONFIG, {}, Context(httpx.AsyncClient(), integration_id=2, cache={}))
    assert broken.secondary == [{"label": "Stopped", "value": 1}]
    assert "engine_version" not in broken.meta and "api_version" not in broken.meta
    assert broken.primary == {"label": "Running", "value": 5, "unit": "/ 6"}


@pytest.mark.parametrize(
    ("status", "payload"),
    [
        (404, {"message": "not found"}),
        (500, {"message": "registry unavailable"}),
        (200, {}),
        (200, {"Descriptor": {}}),
        (200, {"Descriptor": {"Digest": ""}}),
    ],
)
async def test_registry_failure_or_missing_digest_is_unknown(
    monkeypatch: pytest.MonkeyPatch, ctx: Context, status: int, payload: dict[str, Any],
) -> None:
    reference = "example/app:1"
    containers = [{"Id": "aaa", "Names": ["/app"], "Image": reference, "ImageID": "sha256:local",
                   "State": "running", "Status": "Up 1 hour", "Labels": {}}]
    images = [{"Id": "sha256:local", "RepoTags": [reference],
               "RepoDigests": ["example/app@sha256:localdigest"]}]
    distribution_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal distribution_calls
        if request.url.path == "/containers/json":
            return httpx.Response(200, json=containers)
        if request.url.path == "/images/json":
            return httpx.Response(200, json=images)
        if request.url.path.startswith("/distribution/"):
            distribution_calls += 1
            return httpx.Response(status, json=payload)
        return httpx.Response(404)

    install(monkeypatch, handler)
    data = await get_adapter("docker").fetch("containers", CONFIG, {"stats": False}, ctx)
    assert distribution_calls == 1
    assert data.items[0]["update_available"] is None
    assert data.items[0]["status"] == "ok"


async def test_images_list_failure_marks_every_update_unknown_without_registry_calls(
    monkeypatch: pytest.MonkeyPatch, ctx: Context,
) -> None:
    distribution_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal distribution_calls
        if request.url.path == "/containers/json":
            return httpx.Response(200, json=fixture("containers.json"))
        if request.url.path == "/images/json":
            return httpx.Response(403, json={"message": "forbidden"})
        if request.url.path.startswith("/distribution/"):
            distribution_calls += 1
        return httpx.Response(404)

    install(monkeypatch, handler)
    data = await get_adapter("docker").fetch("containers", CONFIG, {"stats": False}, ctx)
    assert distribution_calls == 0
    assert all(item["update_available"] is None for item in data.items)


async def test_registry_lookups_are_concurrency_bounded(monkeypatch: pytest.MonkeyPatch, ctx: Context) -> None:
    count = 12
    containers = []
    images = []
    for index in range(count):
        reference = f"ghcr.io/example/app{index}:latest"
        image_id = f"sha256:{index:064x}"
        containers.append({"Id": f"{index:012x}", "Names": [f"/app{index}"], "Image": reference,
                           "ImageID": image_id, "State": "running", "Status": "Up 1 hour", "Labels": {}})
        images.append({"Id": image_id, "RepoTags": [reference],
                       "RepoDigests": [f"ghcr.io/example/app{index}@sha256:old{index:061x}"]})

    active = 0
    peak = 0
    distribution_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active, peak, distribution_calls
        path = request.url.path
        if path == "/containers/json":
            return httpx.Response(200, json=containers)
        if path == "/images/json":
            return httpx.Response(200, json=images)
        if path.startswith("/distribution/"):
            distribution_calls += 1
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1
            return httpx.Response(200, json={"Descriptor": {"Digest": "sha256:new"}})
        return httpx.Response(404)

    install(monkeypatch, handler)
    data = await get_adapter("docker").fetch("containers", CONFIG, {"stats": False}, ctx)
    assert distribution_calls == count
    assert all(item["update_available"] is True for item in data.items)
    assert peak <= docker_module.UPDATE_PARALLEL
    assert peak >= 2, "the lookups actually ran concurrently"


async def test_image_checks_are_capped(monkeypatch: pytest.MonkeyPatch, ctx: Context) -> None:
    monkeypatch.setattr(docker_module, "UPDATE_IMAGES_LIMIT", 3)
    references = [f"ghcr.io/example/app{index}:latest" for index in range(7)]
    containers = []
    images = []
    for index, reference in enumerate(references):
        image_id = f"sha256:{index:064x}"
        containers.append({"Id": f"{index:012x}", "Names": [f"/app{index}"], "Image": reference,
                           "ImageID": image_id, "State": "running", "Status": "Up 1 hour", "Labels": {}})
        images.append({"Id": image_id, "RepoTags": [reference],
                       "RepoDigests": [f"ghcr.io/example/app{index}@sha256:old{index:061x}"]})
    queried: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/containers/json":
            return httpx.Response(200, json=containers)
        if path == "/images/json":
            return httpx.Response(200, json=images)
        if path.startswith("/distribution/"):
            queried.append(path.split("/distribution/", 1)[1].removesuffix("/json"))
            return httpx.Response(200, json={"Descriptor": {"Digest": "sha256:new"}})
        return httpx.Response(404)

    install(monkeypatch, handler)
    data = await get_adapter("docker").fetch("containers", CONFIG, {"stats": False}, ctx)
    checked = sorted(references)[:3]
    assert sorted(queried) == checked
    by_image = {item["image"]: item["update_available"] for item in data.items}
    for reference in references:
        assert by_image[reference] is (True if reference in checked else None)


async def test_empty_engine_skips_image_lookup_and_unreachable_engine_still_errors(
    monkeypatch: pytest.MonkeyPatch, ctx: Context,
) -> None:
    paths: list[str] = []

    def empty(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/containers/json":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    install(monkeypatch, empty)
    data = await get_adapter("docker").fetch("containers", CONFIG, {"stats": False}, ctx)
    assert data.items == []
    assert data.primary is None
    assert data.secondary == [{"label": "Running", "value": 0}, {"label": "Stopped", "value": 0}]
    assert data.status == "ok"
    assert paths == ["/containers/json"], "no images query when there are no containers"

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    install(monkeypatch, unreachable)
    fresh = Context(httpx.AsyncClient(), integration_id=2, widget_id=2, cache={})
    with pytest.raises(Unreachable) as failure:
        await get_adapter("docker").fetch("containers", CONFIG, {"stats": False}, fresh)
    assert isinstance(failure.value, AdapterError) and failure.value.code == "unreachable"

    def broken(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"message": "engine error"})

    install(monkeypatch, broken)
    again = Context(httpx.AsyncClient(), integration_id=3, widget_id=3, cache={})
    with pytest.raises(AdapterError) as failed:
        await get_adapter("docker").fetch("containers", CONFIG, {"stats": False}, again)
    assert failed.value.code == "http_error"


def test_container_health_and_local_digest_helpers() -> None:
    assert container_health({"Status": "Up 2 hours (healthy)"}) == "healthy"
    assert container_health({"Status": "Up 2 hours (unhealthy)"}) == "unhealthy"
    assert container_health({"Status": "Up 2 seconds (health: starting)"}) == "starting"
    assert container_health({"Status": "Up 3 days"}) is None
    assert container_health({"Status": "Exited (1) 4 minutes ago"}) is None
    assert container_health({}) is None

    images = [{"Id": "sha256:pg", "RepoTags": ["docker.io/library/postgres:16"],
               "RepoDigests": ["postgres@sha256:abc"]}]
    assert local_image_digests(images, "docker.io/library/postgres:16", "sha256:pg") == {"sha256:abc"}
    assert local_image_digests(images, "repo@sha256:pinned") == {"sha256:pinned"}
    assert local_image_digests([{"Id": "sha256:local", "RepoTags": ["local:dev"], "RepoDigests": []}],
                               "local:dev", "sha256:local") == set()


def test_demo_rows_carry_synthetic_health_and_update_fields() -> None:
    docker = get_adapter("docker")
    for tick in (0, 42, 900):
        data = docker.demo("containers", {}, tick)
        rows = {item["title"]: item for item in data.items}
        assert all("health" in item and "update_available" in item for item in data.items)
        assert all(item["update_available"] in (True, False, None) for item in data.items)
        assert rows["radarr"]["health"] == "healthy" and rows["radarr"]["update_available"] is False
        assert rows["radarr"]["status"] == "ok" and "(healthy)" in rows["radarr"]["subtitle"]
        assert rows["sonarr"]["update_available"] is True and rows["sonarr"]["status"] == "warn"
        assert rows["jellyfin"]["health"] == "unhealthy" and rows["jellyfin"]["status"] == "warn"
        assert rows["pihole"]["health"] == "starting" and rows["pihole"]["status"] == "unknown"
        json.dumps(data.model_dump())

    demo_rows = docker.demo("containers", {}, 0).items
    stopped = sum(1 for item in demo_rows if item["state"] != "running")
    summary = docker.demo("summary", {}, 0)
    assert summary.secondary == [
        {"label": "Stopped", "value": stopped},
        {"label": "Version", "value": "27.1.0 · API 1.47"},
    ]
    assert summary.meta["engine_version"] == "27.1.0" and summary.meta["api_version"] == "1.47"


async def test_container_rows_offer_update_and_keep_existing_lifecycle_actions(
    monkeypatch: pytest.MonkeyPatch, ctx: Context,
) -> None:
    paths: list[str] = []
    install(monkeypatch, _inventory_handler(paths))
    data = await get_adapter("docker").fetch("containers", CONFIG, {"stats": False, "show_stopped": True}, ctx)
    rows = {item["title"]: item for item in data.items}

    assert set(CONTAINER_ACTIONS) == {"start", "stop", "restart", "pause", "unpause"}, \
        "the raw lifecycle allowlist stays untouched; update is mediated separately"
    assert [action["id"] for action in rows["radarr"]["actions"]] == ["restart", "stop", "pause", "update"]
    assert [action["id"] for action in rows["sonarr"]["actions"]] == ["restart", "stop", "pause", "update"]
    assert [action["id"] for action in rows["sabnzbd"]["actions"]] == ["start", "update"]

    for row_name in ("radarr", "sonarr", "sabnzbd"):
        update = next(action for action in rows[row_name]["actions"] if action["id"] == "update")
        assert update["label"] == "Update"
        assert update["icon"] == "download"
        assert update["confirm"] is True
        assert update["danger"] is False
        params = update["params"]
        assert set(params) == {"id"}
        assert len(params["id"]) == 64
        assert params["id"].startswith(rows[row_name]["id"])
        assert all(action["params"] == params for action in rows[row_name]["actions"])
