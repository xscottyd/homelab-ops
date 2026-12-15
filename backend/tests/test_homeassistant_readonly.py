"""Home Assistant and the Home page are read-only.

C1a: the Home Assistant adapter no longer offers widget actions, its own
``action`` hook fails closed, and a crafted action on a card is refused by the
existing offered-action guard without an outbound POST.

C1b: the five dedicated Home-page mutation route families are absent from the
generated OpenAPI document, the read-only routes remain, and direct POSTs to
those families are refused without a Home Assistant request.
"""

from __future__ import annotations

import datetime as dt
import re

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.adapters import get_adapter
from app.adapters.base import AdapterError, Context
from app.adapters.homeassistant import HomeAssistantAdapter
from app.services import hass_registry

from .conftest import CSRF, setup_admin

HA = "http://ha.example.com:8123"
CONFIG = {"url": HA, "token": "t"}


def state(entity_id: str, value: str, unit: str = "", **attributes: object) -> dict:
    attrs = dict(attributes)
    if unit:
        attrs["unit_of_measurement"] = unit
    return {
        "entity_id": entity_id,
        "state": value,
        "attributes": attrs,
        "last_changed": "2026-11-26T10:00:00+00:00",
    }


# Every domain that ever carried an action, plus restart-like buttons/scripts.
ENTITIES = [
    state("light.kitchen", "on", friendly_name="Kitchen"),
    state("switch.garden_pump", "off", friendly_name="Garden pump"),
    state("lock.front_door", "locked", friendly_name="Front door"),
    state("automation.evening", "on", friendly_name="Evening"),
    state("cover.garage", "closed", friendly_name="Garage"),
    state("scene.evening", "2026-11-26T21:10:00+00:00", friendly_name="Evening scene"),
    state("script.backup", "off", friendly_name="Backup"),
    state("button.restart", "unknown", friendly_name="Restart"),
    state("input_button.reboot", "unknown", friendly_name="Reboot"),
    state("switch.restart_homeassistant", "on", friendly_name="Restart HA"),
    state("script.restart_like", "off", friendly_name="Restart-like script"),
    state("automation.restart_like", "off", friendly_name="Restart-like automation"),
]
NUMBERS = [state("sensor.plug_1", "40.5", "W"), state("sensor.plug_2", "12", "W")]


@pytest.fixture
def ctx() -> Context:
    return Context(httpx.AsyncClient(), integration_id=1, widget_id=1, cache={})


def _mock_state(entity: dict) -> None:
    respx.get(f"{HA}/api/states/{entity['entity_id']}").mock(return_value=httpx.Response(200, json=entity))


# -- C1a: widget data never offers an action ---------------------------------


@pytest.mark.parametrize("entity", ENTITIES, ids=[one["entity_id"] for one in ENTITIES])
@respx.mock
async def test_entity_widget_offers_no_action(ctx: Context, entity: dict) -> None:
    _mock_state(entity)
    data = await get_adapter("homeassistant").fetch("entity", CONFIG, {"entity_id": entity["entity_id"]}, ctx)
    assert data.primary is not None and data.primary["label"] == entity["attributes"]["friendly_name"]
    assert data.actions == []
    assert "actions" not in data.model_dump(exclude_defaults=True)


@respx.mock
async def test_entities_widget_lists_entities_without_actions(ctx: Context) -> None:
    for one in ENTITIES:
        _mock_state(one)
    options = {"entity_ids": "\n".join(one["entity_id"] for one in ENTITIES)}
    data = await get_adapter("homeassistant").fetch("entities", CONFIG, options, ctx)
    assert len(data.items) == len(ENTITIES)
    assert [item["title"] for item in data.items] == [one["attributes"]["friendly_name"] for one in ENTITIES]
    assert data.actions == []
    assert all("actions" not in item for item in data.items)


@respx.mock
async def test_summary_widget_still_renders_without_actions(ctx: Context) -> None:
    respx.get(f"{HA}/api/states").mock(return_value=httpx.Response(200, json=NUMBERS + ENTITIES))
    data = await get_adapter("homeassistant").fetch(
        "summary", CONFIG, {"entity_ids": "sensor.plug_1\nsensor.plug_2", "aggregation": "sum"}, ctx,
    )
    assert data.primary["value"] == 52.5 and data.primary["unit"] == "W"
    assert data.metrics == {"value": 52.5}
    assert data.actions == []


@respx.mock
async def test_history_widget_still_renders_without_actions(ctx: Context) -> None:
    now = dt.datetime.now(dt.UTC)
    rows = [
        {"entity_id": "sensor.indoor", "state": "20.0", "last_changed": (now - dt.timedelta(minutes=40)).isoformat()},
        {"state": "22.0", "last_changed": (now - dt.timedelta(minutes=10)).isoformat()},
    ]
    respx.get(f"{HA}/api/states").mock(return_value=httpx.Response(200, json=[
        state("sensor.indoor", "22.0", "°C", friendly_name="Indoor"),
    ]))
    respx.get(url__startswith=f"{HA}/api/history/period/").mock(return_value=httpx.Response(200, json=[rows]))
    data = await get_adapter("homeassistant").fetch(
        "history", CONFIG, {"entity_ids": "sensor.indoor", "range": "1h"}, ctx,
    )
    assert data.meta["lines"][0]["label"] == "Indoor" and data.status == "ok"
    assert data.actions == []


def test_demo_data_for_every_widget_has_no_actions() -> None:
    adapter = get_adapter("homeassistant")
    assert adapter.widgets
    for widget in adapter.widgets:
        options = {field.name: field.default for field in widget.options}
        for tick in (0, 7, 41):
            data = adapter.demo(widget.kind, options, tick)
            assert data.primary or data.items, f"{widget.kind} at tick {tick} is empty"
            assert data.actions == [], f"{widget.kind} at tick {tick} offered an action"
            assert all("actions" not in item for item in data.items), f"{widget.kind} item offered an action"


@pytest.mark.parametrize(("widget_kind", "action_id", "params"), [
    ("entity", "light.turn_on", {"entity_id": "light.kitchen"}),
    ("entity", "lock.unlock", {"entity_id": "lock.front_door"}),
    ("entity", "homeassistant.restart", {}),
    ("entities", "scene.turn_on", {"entity_id": "scene.evening"}),
])
async def test_action_entry_point_fails_closed_without_a_request(
    ctx: Context, widget_kind: str, action_id: str, params: dict,
) -> None:
    adapter = HomeAssistantAdapter()
    with respx.mock(assert_all_called=False) as router:
        services = router.post(url__startswith=f"{HA}/api/services/")
        with pytest.raises(AdapterError) as caught:
            await adapter.action(widget_kind, action_id, params, CONFIG, {}, ctx)
    assert caught.value.code == "read_only"
    assert not services.called
    assert len(router.calls) == 0


def test_a_crafted_widget_action_is_refused_without_an_outbound_post(client: TestClient) -> None:
    setup_admin(client)
    integration = client.post(
        "/api/v1/integrations",
        json={"kind": "homeassistant", "name": "Home", "config": CONFIG},
        headers=CSRF,
    )
    assert integration.status_code == 201, integration.text
    board = client.post("/api/v1/boards", json={"name": "Wall"}, headers=CSRF)
    assert board.status_code == 201, board.text
    widget = client.post(
        f"/api/v1/pages/{board.json()['pages'][0]['id']}/widgets",
        json={
            "kind": "homeassistant.entity",
            "integration_id": integration.json()["id"],
            "options": {"entity_id": "light.kitchen"},
        },
        headers=CSRF,
    )
    assert widget.status_code == 201, widget.text
    widget_id = widget.json()["widget"]["id"]

    with respx.mock(assert_all_called=False) as router:
        router.get(f"{HA}/api/states/light.kitchen").mock(return_value=httpx.Response(
            200, json=state("light.kitchen", "on", friendly_name="Kitchen"),
        ))
        services = router.post(url__startswith=f"{HA}/api/services/")
        refreshed = client.post(f"/api/v1/widgets/{widget_id}/refresh", headers=CSRF)
        assert refreshed.status_code == 200, refreshed.text
        assert refreshed.json()["actions"] == []

        for action_id in ("light.turn_on", "light.turn_off", "lock.unlock", "scene.turn_on"):
            answer = client.post(
                f"/api/v1/widgets/{widget_id}/actions/{action_id}",
                json={"params": {"entity_id": "light.kitchen"}},
                headers=CSRF,
            )
            assert answer.status_code == 400, f"{action_id}: {answer.text}"
            assert answer.json()["detail"]["code"] == "no_such_action"
        assert not services.called


# -- C1b: Home-page mutation routes are gone ---------------------------------


MUTATION_PATH_PATTERNS = (
    r"/pages/\{page_id\}/home/lights/\{element_id\}$",
    r"/pages/\{page_id\}/home/climates/\{element_id\}$",
    r"/pages/\{page_id\}/home/scenes/\{element_id\}$",
    r"/pages/\{page_id\}/home/switches/\{element_id\}$",
    r"/pages/\{page_id\}/home/covers/\{element_id\}$",
)

READ_ONLY_ROUTES = {
    "/api/v1/pages/{page_id}/home": {"get", "put"},
    "/api/v1/pages/{page_id}/home/lights": {"get"},
    "/api/v1/pages/{page_id}/home/climates": {"get"},
    "/api/v1/pages/{page_id}/home/scenes": {"get"},
    "/api/v1/pages/{page_id}/home/switches": {"get"},
    "/api/v1/pages/{page_id}/home/switches/{element_id}/energy": {"get"},
    "/api/v1/pages/{page_id}/home/covers": {"get"},
    "/api/v1/pages/{page_id}/home/contacts": {"get"},
    "/api/v1/pages/{page_id}/home/readings": {"get"},
    "/api/v1/pages/{page_id}/home/sensors": {"get"},
    "/api/v1/pages/{page_id}/home/stats/{element_id}": {"get"},
    "/api/v1/pages/{page_id}/home/climates/{element_id}/history": {"get"},
}


def test_openapi_exposes_no_home_mutation_routes() -> None:
    from app.main import app

    paths = app.openapi()["paths"]
    offending = [
        path
        for path, operations in paths.items()
        if "post" in operations and any(re.search(pattern, path) for pattern in MUTATION_PATH_PATTERNS)
    ]
    assert offending == [], f"Home-page mutation routes are still exposed: {offending}"


def test_read_only_home_routes_remain_in_openapi() -> None:
    from app.main import app

    paths = app.openapi()["paths"]
    for path, methods in READ_ONLY_ROUTES.items():
        assert path in paths, f"read-only route is gone: {path}"
        assert methods <= set(paths[path]), f"{path} lost a method: {sorted(paths[path])}"


HOME_ELEMENTS = [
    {"id": "ceiling", "type": "light", "x": 16, "y": 16, "rid": "r-ceiling", "entity_id": "light.ceiling", "name": "Ceiling"},
    {"id": "hall", "type": "climate", "x": 16, "y": 80, "rid": "r-hall", "entity_id": "climate.hall", "name": "Hall"},
    {"id": "evening", "type": "scene", "x": 16, "y": 144, "rid": "r-evening", "entity_id": "scene.evening", "name": "Evening"},
    {"id": "pump", "type": "switch", "x": 16, "y": 208, "rid": "r-pump", "entity_id": "switch.pump", "name": "Pump"},
    {"id": "garage", "type": "cover", "x": 16, "y": 272, "rid": "r-garage", "entity_id": "cover.garage", "name": "Garage"},
]


def _home_page(client: TestClient) -> dict:
    integration = client.post(
        "/api/v1/integrations",
        json={"kind": "homeassistant", "name": "Home", "config": CONFIG},
        headers=CSRF,
    )
    assert integration.status_code == 201, integration.text
    board = client.post("/api/v1/boards", json={"name": "House"}, headers=CSRF)
    assert board.status_code == 201, board.text
    made = client.post(
        f"/api/v1/boards/{board.json()['slug']}/pages",
        json={"name": "Home", "kind": "home", "integration_id": integration.json()["id"]},
        headers=CSRF,
    )
    assert made.status_code == 201, made.text
    page = next(one for one in made.json()["pages"] if one["kind"] == "home")
    saved = client.put(f"/api/v1/pages/{page['id']}/home", json={"elements": HOME_ELEMENTS}, headers=CSRF)
    assert saved.status_code == 200, saved.text
    assert len(saved.json()["layout"]["elements"]) == len(HOME_ELEMENTS)
    return page


@pytest.mark.parametrize(("path", "body"), [
    ("lights/ceiling", {"on": True}),
    ("climates/hall", {"target": 21.0}),
    ("scenes/evening", {"stop": False}),
    ("switches/pump", {"on": True}),
    ("covers/garage", {"action": "open"}),
])
def test_direct_home_mutation_posts_are_refused_without_a_home_assistant_request(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, path: str, body: dict,
) -> None:
    setup_admin(client)
    page = _home_page(client)

    async def refuse(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("a home mutation route reached Home Assistant")

    monkeypatch.setattr(hass_registry, "_ask", refuse)
    with respx.mock(assert_all_called=False) as router:
        answer = client.post(f"/api/v1/pages/{page['id']}/home/{path}", json=body, headers=CSRF)
    assert answer.status_code in (404, 405), answer.text
    assert len(router.calls) == 0
