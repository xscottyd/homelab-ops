"""Unraid: one GraphQL request per part, so one refusal cannot empty every card.

The five top-level fields are non-null in Unraid's schema. An error in one of
them nulls the whole answer, ``data: null``, which is what the fake server
below does, exactly as a GraphQL server would for a single combined query.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from app.adapters import get_adapter
from app.adapters.base import AdapterError, Context, shape_for_display
from app.adapters.unraid import UnraidAdapter
from app.services import unraid_open_files

URL = "https://tower.example.com"
CONFIG = {"url": URL, "api_key": "key"}
FIXTURES = Path(__file__).parent / "fixtures" / "unraid"
ANSWERS = {
    "info": {"os": {"uptime": "2026-09-01T08:00:00.000Z"}, "cpu": {"brand": "Example CPU"}},
    "metrics": {"cpu": {"percentTotal": 12.34}, "memory": {"percentTotal": 41.0, "used": "1", "total": "2"}},
    "array": {
        "state": "STARTED",
        "capacity": {"kilobytes": {"used": "750", "total": "1000", "free": "250"}},
        "parities": [{"name": "parity", "status": "DISK_OK", "temp": 31}],
        "disks": [{"name": "disk1", "status": "DISK_OK", "temp": 35, "fsSize": 1000, "fsUsed": 880}],
    },
    "docker": {"containers": [{"names": ["/plex"], "state": "RUNNING"}, {"names": ["/old"], "state": "EXITED"}]},
    "vms": {"domain": [{"name": "Home Assistant", "state": "RUNNING"}, {"name": "Windows", "state": "SHUTOFF"}]},
}


@pytest.fixture
def ctx() -> Context:
    return Context(httpx.AsyncClient(), integration_id=1, widget_id=1, cache={})


def serve(refused: dict[str, str] | None = None) -> list[str]:
    """Answer each query like Unraid would; returns the parts asked for, in order."""
    refused = refused or {}
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == "key"
        query = json.loads(request.content)["query"]
        parts = [part for part in ANSWERS if re.search(rf"(?<![a-z]){part}\s*\{{", query)]
        asked.extend(parts)
        errors = [{"message": refused[part], "path": [part]} for part in parts if part in refused]
        if errors:
            # A non-null field failed: GraphQL nulls everything up to the root.
            return httpx.Response(200, json={"data": None, "errors": errors})
        return httpx.Response(200, json={"data": {part: ANSWERS[part] for part in parts}})

    respx.post(f"{URL}/graphql").mock(side_effect=answer)
    return asked


@respx.mock
async def test_every_card_reads_what_it_shows(ctx: Context) -> None:
    asked = serve()
    unraid = get_adapter("unraid")

    system = await unraid.fetch("system", CONFIG, {}, ctx)
    assert sorted(asked) == ["array", "info", "metrics"], "the system card has no business with Docker or VMs"
    assert system.primary == {"label": "CPU", "value": 12.3, "unit": "%"}
    assert [entry["value"] for entry in system.secondary] == [41.0, 75.0, "2026-09-01"]
    assert system.status == "ok"

    disks = await unraid.fetch("array", CONFIG, {}, ctx)
    assert [(item["title"], item.get("progress")) for item in disks.items] == [("parity", None), ("disk1", 88.0)]

    guests = await unraid.fetch("guests", CONFIG, {}, ctx)
    assert guests.primary == {"label": "Containers running", "value": 1, "unit": "/ 2"}
    assert guests.secondary == [{"label": "VMs", "value": "1 / 2"}]


@respx.mock
async def test_the_array_can_be_drawn_as_capacity_bars(ctx: Context) -> None:
    answer = {
        "data": {
            "array": {
                "state": "STARTED",
                "capacity": {"kilobytes": {"used": "750", "total": "1000", "free": "250"}},
                "parities": [],
                "disks": [
                    {"name": "disk1", "status": "DISK_OK", "temp": 35, "fsSize": 1000, "fsUsed": 880},
                    {"name": "disk2", "status": "DISK_OK", "temp": 38, "fsSize": 1000, "fsUsed": 640},
                    {"name": "disk3", "status": "DISK_OK", "temp": 37},
                ],
            }
        }
    }
    respx.post(f"{URL}/graphql").mock(return_value=httpx.Response(200, json=answer))
    unraid = get_adapter("unraid")

    raw = await unraid.fetch("array", CONFIG, {}, ctx)
    assert [(item["title"], item["value"], item.get("progress"), item.get("unit")) for item in raw.items] == [
        ("disk1", 88.0, 88.0, "%"),
        ("disk2", 64.0, 64.0, "%"),
        # No size reported: no share, and never 100 percent invented for it.
        ("disk3", None, None, ""),
    ]
    assert raw.items[0]["display"] == "35 °C"

    shaped = shape_for_display(raw, unraid, "array", {"view": "bars"})
    assert shaped.meta["renderer"] == "bars"
    assert [item["title"] for item in shaped.items] == ["disk1", "disk2", "disk3"]


@respx.mock
async def test_a_switched_off_vm_service_empties_no_card(ctx: Context) -> None:
    """Issue #3 is a candidate: one refused part used to null the whole answer,
    and every card of the connection showed the same error."""
    serve(refused={"vms": "VMs are not available"})
    unraid = get_adapter("unraid")

    system = await unraid.fetch("system", CONFIG, {}, ctx)
    assert system.primary == {"label": "CPU", "value": 12.3, "unit": "%"}
    disks = await unraid.fetch("array", CONFIG, {}, ctx)
    assert len(disks.items) == 2
    guests = await unraid.fetch("guests", CONFIG, {}, ctx)
    assert guests.primary == {"label": "Containers running", "value": 1, "unit": "/ 2"}
    assert guests.secondary == [{"label": "VMs", "value": "?"}]


@respx.mock
async def test_a_card_without_its_own_part_says_why(ctx: Context) -> None:
    serve(refused={"docker": "Forbidden resource"})
    with pytest.raises(AdapterError) as refused:
        await get_adapter("unraid").fetch("guests", CONFIG, {}, ctx)
    assert refused.value.code == "graphql_error"
    assert "docker" in refused.value.message and "Forbidden resource" in refused.value.message


@respx.mock
async def test_the_system_card_marks_a_missing_array_instead_of_failing(ctx: Context) -> None:
    serve(refused={"array": "Forbidden resource", "info": "Forbidden resource"})
    system = await get_adapter("unraid").fetch("system", CONFIG, {}, ctx)
    assert system.primary == {"label": "CPU", "value": 12.3, "unit": "%"}
    assert [entry["value"] for entry in system.secondary] == [41.0, "?", "?"]


@respx.mock
async def test_the_connection_test_names_what_it_cannot_read(ctx: Context) -> None:
    serve(refused={"vms": "VMs are not available"})
    text = await get_adapter("unraid").test(CONFIG, ctx)
    assert text.startswith("Unraid answers, array is STARTED.")
    assert "vms" in text and "VMs are not available" in text


@respx.mock
async def test_the_connection_test_fails_when_nothing_is_readable(ctx: Context) -> None:
    serve(refused={part: "Invalid API key" for part in ANSWERS})
    with pytest.raises(AdapterError) as refused:
        await get_adapter("unraid").test(CONFIG, ctx)
    assert "Invalid API key" in refused.value.message


@respx.mock
async def test_parts_are_shared_between_cards_for_a_few_seconds(ctx: Context) -> None:
    asked = serve()
    unraid = get_adapter("unraid")
    await unraid.fetch("system", CONFIG, {}, ctx)
    await unraid.fetch("array", CONFIG, {}, ctx)
    assert asked.count("array") == 1


def load_fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def serve_responses(responses: dict[str, Any], *, legacy_vms: bool = False, vms_error: str | None = None) -> list[str]:
    """Answer each part from a fixture; optionally reject ``vms.domains`` like a 7.2 server."""
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == "key"
        query = json.loads(request.content)["query"]
        asked.append(query)
        part = next(name for name in responses if re.search(rf"(?<![a-z]){name}\s*\{{", query))
        if part == "vms" and vms_error is not None:
            return httpx.Response(200, json={"data": None, "errors": [{"message": vms_error, "path": ["vms"]}]})
        if part == "vms" and legacy_vms and "domains" in query:
            # GraphQL validation error of a 7.2 schema without vms.domains.
            return httpx.Response(200, json={
                "data": None,
                "errors": [{
                    "message": 'Cannot query field "domains" on type "Vms".',
                    "locations": [{"line": 1, "column": 9}],
                    "extensions": {"code": "GRAPHQL_VALIDATION_FAILED"},
                }],
            })
        return httpx.Response(200, json=responses[part])

    respx.post(f"{URL}/graphql").mock(side_effect=answer)
    return asked


@respx.mock
async def test_73_fixture_reads_domains_and_counts_two_running_vms(ctx: Context) -> None:
    responses = load_fixture("v73_responses.json")
    domains = responses["vms"]["data"]["vms"]["domains"]
    assert [domain["name"] for domain in domains] == ["Hermes", "Cosmos"]
    assert [domain["state"] for domain in domains] == ["RUNNING", "RUNNING"]
    assert all(domain["id"] for domain in domains)

    asked = serve_responses(responses)
    guests = await get_adapter("unraid").fetch("guests", CONFIG, {}, ctx)
    assert guests.primary == {"label": "Containers running", "value": 1, "unit": "/ 2"}
    assert guests.secondary == [{"label": "VMs", "value": "2 / 2"}]
    vms_queries = [query for query in asked if re.search(r"(?<![a-z])vms\s*\{", query)]
    assert len(vms_queries) == 1 and "domains" in vms_queries[0]


@respx.mock
async def test_72_fixture_falls_back_to_legacy_domain_and_remembers_the_shape(ctx: Context) -> None:
    responses = load_fixture("v72_responses.json")
    asked = serve_responses(responses, legacy_vms=True)
    unraid = get_adapter("unraid")

    guests = await unraid.fetch("guests", CONFIG, {}, ctx)
    assert guests.primary == {"label": "Containers running", "value": 1, "unit": "/ 2"}
    assert guests.secondary == [{"label": "VMs", "value": "1 / 2"}]
    vms_queries = [query for query in asked if re.search(r"(?<![a-z])vms\s*\{", query)]
    assert len(vms_queries) == 2
    assert "domains" in vms_queries[0] and "domain {" in vms_queries[1]

    # A later refresh still knows 7.2 answered and does not retry the 7.3 query.
    ctx.cache.pop("unraid:vms")
    guests_again = await unraid.fetch("guests", CONFIG, {}, ctx)
    assert guests_again.secondary == [{"label": "VMs", "value": "1 / 2"}]
    vms_queries = [query for query in asked if re.search(r"(?<![a-z])vms\s*\{", query)]
    assert len(vms_queries) == 3
    assert "domain {" in vms_queries[2] and "domains" not in vms_queries[2]


@respx.mock
async def test_a_non_schema_vms_error_is_surfaced_without_fallback(ctx: Context) -> None:
    responses = load_fixture("v73_responses.json")
    asked = serve_responses(responses, vms_error="VMs are not available")
    with pytest.raises(AdapterError) as refused:
        await UnraidAdapter()._part(CONFIG, ctx, "vms", 0)
    assert refused.value.code == "graphql_error"
    assert "VMs are not available" in refused.value.message
    vms_queries = [query for query in asked if re.search(r"(?<![a-z])vms\s*\{", query)]
    assert len(vms_queries) == 1 and "domains" in vms_queries[0]


@respx.mock
async def test_partial_forbidden_docker_keeps_the_other_parts_rendering(ctx: Context) -> None:
    responses = load_fixture("partial_forbidden_docker.json")
    serve_responses(responses)
    unraid = UnraidAdapter()

    system = await unraid.fetch("system", CONFIG, {}, ctx)
    assert system.primary == {"label": "CPU", "value": 12.3, "unit": "%"}
    assert [entry["value"] for entry in system.secondary] == [41.0, 75.0, "2026-09-01"]

    disks = await unraid.fetch("array", CONFIG, {}, ctx)
    assert len(disks.items) == 2

    found = await unraid._parts(CONFIG, ctx, ("docker", "vms"), cache=0)
    assert isinstance(found["docker"], AdapterError)
    assert found["docker"].code == "graphql_error"
    assert "Forbidden resource" in found["docker"].message
    assert [vm["name"] for vm in found["vms"]["domains"]] == ["Hermes", "Cosmos"]

    with pytest.raises(AdapterError) as refused:
        await unraid.fetch("guests", CONFIG, {}, ctx)
    assert refused.value.code == "graphql_error"
    assert "docker" in refused.value.message and "Forbidden resource" in refused.value.message

    text = await unraid.test(CONFIG, ctx)
    assert text.startswith("Unraid answers, array is STARTED.")
    assert "Unraid refused the docker part: Forbidden resource" in text
    assert "vms" not in text


def _open_files_document(
    count: int,
    *,
    generated_at: datetime | None = None,
    truncated: bool = False,
    mode: str = "r",
) -> str:
    moment = (generated_at or datetime.now(UTC)).isoformat().replace("+00:00", "Z")
    return json.dumps({
        "generated_at": moment,
        "truncated": truncated,
        "files": [
            {
                "pid": index + 1,
                "process": "smbd",
                "user": "nobody",
                "mode": mode,
                "path": f"/mnt/user/media/example-{index:03d}.mkv",
                "share": "media",
            }
            for index in range(count)
        ],
    })


def test_open_files_widget_is_declared_as_an_unshareable_list() -> None:
    widget = get_adapter("unraid").widget("open_files")
    assert widget.renderer == "list"
    assert widget.refresh_seconds == 60
    assert widget.metrics == ()
    assert widget.default_size[0] >= widget.min_size[0]
    assert widget.default_size[1] >= widget.min_size[1]
    assert "shared" in widget.description.lower() or "kiosk" in widget.description.lower()


def test_open_files_helper_fields_and_secret_marking() -> None:
    fields = {field.name: field for field in get_adapter("unraid").fields}
    assert fields["url"].required and fields["url"].type == "url"
    assert fields["api_key"].required and fields["api_key"].secret and fields["api_key"].type == "password"
    url = fields["open_files_url"]
    assert url.type == "url" and url.secret is False and url.required is False
    assert url.label == "Open-files helper URL"
    assert "8443" in url.help
    token = fields["open_files_token"]
    assert token.type == "password" and token.secret is True and token.required is False
    assert token.label == "Open-files helper token"
    assert "/boot/config/plugins/homelab-ops/token" in token.help
    for removed in ("ssh_host", "ssh_user", "ssh_port", "ssh_private_key", "ssh_host_key"):
        assert removed not in fields, removed


def test_open_files_token_is_encrypted_masked_and_never_exported_in_clear(data_dir: Path) -> None:
    from app.crypto import is_encrypted
    from app.models import Integration
    from app.services.integrations import export_config, public_config, resolve_config, store_config

    token = "example-open-files-token-material"
    stored = store_config("unraid", {
        "url": URL,
        "api_key": "graphql-api-key",
        "open_files_url": "https://tower:8443",
        "open_files_token": token,
    })
    assert stored["open_files_url"] == "https://tower:8443"
    for name in ("api_key", "open_files_token"):
        assert is_encrypted(stored[name]), name
    assert stored["open_files_token"] != token
    assert token not in str(stored["open_files_token"])

    row = Integration(kind="unraid", name="Unraid", config=stored)
    resolved = resolve_config(row)
    assert resolved["open_files_token"] == token

    public = public_config(row)
    assert public["open_files_token"] == "********"
    assert public["api_key"] == "********"
    assert public["open_files_url"] == "https://tower:8443"

    exported = export_config(row)
    assert exported["open_files_token"].startswith("${NEXDECK_UNRAID_")
    assert token not in str(exported)
    assert exported["open_files_url"] == "https://tower:8443"


@respx.mock
async def test_open_files_fetch_maps_a_fresh_snapshot(ctx: Context, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_snapshot(config: dict[str, Any], context: Context) -> unraid_open_files.OpenFiles:
        return unraid_open_files.parse_output(_open_files_document(1))

    monkeypatch.setattr(unraid_open_files, "snapshot", fake_snapshot)
    data = await get_adapter("unraid").fetch("open_files", CONFIG, {}, ctx)
    assert data.status == "ok"
    assert data.items == [{
        "title": "/mnt/user/media/example-000.mkv",
        "subtitle": "smbd · nobody · r",
        "status": "ok",
    }]
    assert data.meta["total"] == 1 and data.meta["truncated"] is False
    assert data.meta["stale"] is False
    assert not ctx.cache.get("unraid:metrics"), "open_files must not ask the GraphQL parts"


@respx.mock
async def test_open_files_fetch_caps_display_and_marks_truncated(ctx: Context, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_snapshot(config: dict[str, Any], context: Context) -> unraid_open_files.OpenFiles:
        return unraid_open_files.parse_output(_open_files_document(120, mode="rw"))

    monkeypatch.setattr(unraid_open_files, "snapshot", fake_snapshot)
    data = await get_adapter("unraid").fetch("open_files", CONFIG, {}, ctx)
    assert len(data.items) == 50
    assert data.meta["total"] == 120
    assert data.meta["shown"] == 50
    assert data.meta["truncated"] is True
    assert data.status == "warn"
    assert data.items[0]["subtitle"] == "smbd · nobody · rw"
    assert data.items[0]["status"] == "warn"


@respx.mock
async def test_open_files_fetch_marks_a_stale_snapshot(ctx: Context, monkeypatch: pytest.MonkeyPatch) -> None:
    old = datetime.now(UTC) - timedelta(hours=2)

    async def fake_snapshot(config: dict[str, Any], context: Context) -> unraid_open_files.OpenFiles:
        return unraid_open_files.parse_output(_open_files_document(1, generated_at=old))

    monkeypatch.setattr(unraid_open_files, "snapshot", fake_snapshot)
    data = await get_adapter("unraid").fetch("open_files", CONFIG, {}, ctx)
    assert data.status == "warn"
    assert data.meta["stale"] is True
    assert len(data.items) == 1


@respx.mock
async def test_open_files_without_helper_token_raises_instead_of_an_empty_healthy_list(ctx: Context) -> None:
    with pytest.raises(AdapterError) as refused:
        await get_adapter("unraid").fetch("open_files", CONFIG, {}, ctx)
    assert refused.value.code == "unraid_open_files_config_invalid"
    assert "token" in refused.value.message.lower()
    assert "/boot/config/plugins/homelab-ops/token" in refused.value.hint
    assert "ssh" not in refused.value.message.lower()


@respx.mock
async def test_open_files_transport_failure_raises_instead_of_an_empty_healthy_list(
    ctx: Context, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken_transport(config: dict[str, Any], context: Context) -> unraid_open_files.OpenFiles:
        raise AdapterError(
            "The Unraid open-files helper did not answer within 10 seconds.",
            code="open_files_timeout",
        )

    monkeypatch.setattr(unraid_open_files, "snapshot", broken_transport)
    with pytest.raises(AdapterError) as refused:
        await get_adapter("unraid").fetch("open_files", CONFIG, {}, ctx)
    assert refused.value.code == "open_files_timeout"


def test_open_files_demo_uses_only_synthetic_mnt_user_paths() -> None:
    data = get_adapter("unraid").demo("open_files", {}, 0)
    assert data.items, "the demo card shows sample rows"
    assert all(str(item["title"]).startswith("/mnt/user/") for item in data.items)
    assert all(item["status"] in ("ok", "warn") for item in data.items)
    assert all(" · " in item["subtitle"] for item in data.items)


def test_docker_and_vm_widgets_are_control_lists() -> None:
    unraid = get_adapter("unraid")
    docker = unraid.widget("docker")
    vms = unraid.widget("vms")
    assert docker.renderer == "list" and docker.metrics == ("running",)
    assert vms.renderer == "list" and vms.metrics == ("running",)
    assert docker.refresh_seconds == 30 and vms.refresh_seconds == 30


@respx.mock
async def test_docker_widget_offers_state_bound_actions_with_the_read_target(ctx: Context) -> None:
    responses = load_fixture("v73_responses.json")
    serve_responses(responses)
    data = await get_adapter("unraid").fetch("docker", CONFIG, {}, ctx)

    rows = {item["title"]: item for item in data.items}
    assert set(rows) == {"example-running", "example-stopped"}
    running = rows["example-running"]
    assert running["id"] == "example-running"
    actions = {action["id"]: action for action in running["actions"]}
    assert set(actions) == {"restart", "stop", "update"}
    assert all(action["params"] == {"id": "example-running"} for action in actions.values())
    assert actions["stop"]["confirm"] is True and actions["stop"]["danger"] is True
    assert actions["restart"]["confirm"] is True and actions["restart"]["danger"] is False
    assert actions["update"]["confirm"] is True
    assert actions["update"]["label"] == "Update"

    stopped = rows["example-stopped"]
    stopped_actions = {action["id"]: action for action in stopped["actions"]}
    assert set(stopped_actions) == {"start", "update"}
    assert stopped_actions["start"]["confirm"] is False and stopped_actions["start"]["danger"] is False
    assert all(action["params"] == {"id": "example-stopped"} for action in stopped_actions.values())


@respx.mock
async def test_vm_widget_binds_actions_to_the_latest_domain_id_or_legacy_name(ctx: Context) -> None:
    responses = load_fixture("v73_responses.json")
    serve_responses(responses)
    data = await get_adapter("unraid").fetch("vms", CONFIG, {}, ctx)
    rows = {item["title"]: item for item in data.items}
    assert rows["Hermes"]["id"] == "9f1c2a10-0000-4000-8000-000000000001"
    hermes_actions = {action["id"]: action for action in rows["Hermes"]["actions"]}
    assert set(hermes_actions) == {"stop", "reboot"}
    assert hermes_actions["stop"]["params"] == {"id": "9f1c2a10-0000-4000-8000-000000000001"}
    assert hermes_actions["stop"]["confirm"] is True and hermes_actions["stop"]["danger"] is True
    assert hermes_actions["reboot"]["confirm"] is True and hermes_actions["reboot"]["label"] == "Reboot"

    legacy = load_fixture("v72_responses.json")
    legacy_ctx = Context(httpx.AsyncClient(), integration_id=2, widget_id=2, cache={})
    serve_responses(legacy, legacy_vms=True)
    data = await get_adapter("unraid").fetch("vms", CONFIG, {}, legacy_ctx)
    legacy_rows = {item["title"]: item for item in data.items}
    assert legacy_rows["Hermes"]["id"] == "Hermes"
    assert [action["id"] for action in legacy_rows["Hermes"]["actions"]] == ["stop", "reboot"]
    assert legacy_rows["Cosmos"]["id"] == "Cosmos"
    assert [action["id"] for action in legacy_rows["Cosmos"]["actions"]] == ["start"]
    assert legacy_rows["Cosmos"]["actions"][0]["params"] == {"id": "Cosmos"}


@respx.mock
async def test_rows_with_unsafe_read_targets_offer_no_actions(ctx: Context) -> None:
    responses = load_fixture("unsafe_targets.json")
    serve_responses(responses)
    unraid = get_adapter("unraid")
    docker = await unraid.fetch("docker", CONFIG, {}, ctx)
    by_title = {item["title"]: item for item in docker.items}
    assert by_title["bad name"]["actions"] == []
    assert by_title["../escape"]["actions"] == []
    assert {action["id"] for action in by_title["safe-container"]["actions"]} == {"restart", "stop", "update"}

    vms = await unraid.fetch("vms", CONFIG, {}, Context(httpx.AsyncClient(), integration_id=3, widget_id=3, cache={}))
    vm_rows = {item["title"]: item for item in vms.items}
    assert vm_rows["Bad VM"]["actions"] == []
    assert vm_rows["Escape VM"]["actions"] == []
    assert {action["id"] for action in vm_rows["Safe VM"]["actions"]} == {"stop", "reboot"}
