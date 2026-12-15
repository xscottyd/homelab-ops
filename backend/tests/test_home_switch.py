"""Lamps on a home page are read-only.

The lamps a page places are read and offered through GET routes; the old
dedicated POST mutation route is gone and nothing reaches Home Assistant's
service API. What remains tested here: that refusal, how a lamp's state is
parsed (``hass_registry.light_state``), and the live ``home`` event told to
open pages by ``HomeLive``.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import respx
from fastapi.testclient import TestClient

from app.services import hass_registry, home_control
from app.services.sse import board_topic, hub

from .conftest import CSRF, setup_admin
from .test_home_page import _board, _hass, _heading, _made

LAMPS = [
    {"id": "ceiling", "type": "light", "x": 16, "y": 48, "rid": "r-ceiling", "entity_id": "light.ceiling", "name": "Ceiling light"},
    {"id": "counter", "type": "light", "x": 288, "y": 48, "rid": "r-counter", "entity_id": "light.kitchen_counter", "name": "Kitchen counter"},
    # Placed under a name Home Assistant has changed since; the registry id still finds it.
    {"id": "floor", "type": "light", "x": 560, "y": 48, "rid": "r-floor", "entity_id": "light.renamed_since", "name": "Floor lamp"},
    {"id": "bed", "type": "light", "x": 16, "y": 104, "rid": "r-bed", "entity_id": "light.bedside", "name": "Bedside lamp"},
    {"id": "gone", "type": "light", "x": 288, "y": 104, "rid": "r-unknown", "entity_id": "light.thrown_away", "name": "Thrown away"},
    {"id": "hidden", "type": "light", "x": 560, "y": 104, "rid": "r-hidden", "entity_id": "light.old_bulb", "name": "Old bulb"},
    {"id": "strip", "type": "light", "x": 16, "y": 160, "rid": "r-tv", "entity_id": "light.tv_strip", "name": "LED strip"},
    {"id": "path", "type": "light", "x": 288, "y": 160, "rid": "r-path", "entity_id": "light.garden_path", "name": "Garden path"},
    _heading("living", "Living room"),
]
HA = "http://ha.example.com:8123"


def _drain(listener) -> list[dict]:
    """The ``home`` events a subscriber of the hub has received, as their payloads."""
    found = []
    while not listener.queue.empty():
        message = listener.queue.get_nowait()
        if message.startswith("event: home\n"):
            found.append(json.loads(message.split("data: ", 1)[1]))
    return found


def _real_house(client: TestClient, monkeypatch) -> tuple[dict, dict]:
    """A Home Assistant that is not the demo: its registry from ``demo_registry``."""
    entities, devices, areas, states = hass_registry.demo_registry()

    async def ask(config, commands):
        return [entities, devices, areas, {"unit_system": {"temperature": "°C"}}] + ([list(states.values())] if len(commands) > 4 else [])

    monkeypatch.setattr(hass_registry, "_ask", ask)
    setup_admin(client)
    board = _board(client)
    page = _made(client, board, _hass(client)["id"])
    saved = client.put(f"/api/v1/pages/{page['id']}/home", json={"elements": LAMPS}, headers=CSRF)
    assert saved.status_code == 200, saved.text
    return board, page


@respx.mock
def test_the_light_mutation_route_is_gone_and_never_reaches_home_assistant(client: TestClient, monkeypatch) -> None:
    every = respx.route().mock(return_value=httpx.Response(200, json=[]))
    _board_, page = _real_house(client, monkeypatch)
    answer = client.post(f"/api/v1/pages/{page['id']}/home/lights/ceiling", json={"on": False}, headers=CSRF)
    assert answer.status_code in (404, 405), answer.text
    assert every.called is False, "a removed route must not reach Home Assistant"


async def test_a_page_hears_of_a_lamp_at_most_every_quarter_second_and_always_of_the_last_change(monkeypatch) -> None:
    live = home_control.HomeLive()
    looked: list[int] = []

    def watchers(integration_id, cache):
        looked.append(integration_id)
        return {"light.ceiling": [(5, 9, "ceiling", "lights", {})]}

    monkeypatch.setattr(live, "_watchers", watchers)
    on = hass_registry.demo_registry()[3]["light.ceiling"]
    listener = hub.subscribe({board_topic(5)})
    try:
        live.touched(1, {}, "light.ceiling", {**on, "state": "off"})
        live.touched(1, {}, "light.ceiling", {**on, "attributes": {**on["attributes"], "brightness": 100}})
        live.touched(1, {}, "light.ceiling", on)
        live.touched(1, {}, "lock.front_door", on)
        assert listener.queue.qsize() == 1, "the first at once, the rest held back"
        await asyncio.sleep(home_control.PUSH_INTERVAL + 0.15)
        first, last = _drain(listener)
    finally:
        hub.unsubscribe(listener)
    assert looked == [1, 1, 1], "a lock changing is not even looked up: a house sends dozens of changes a second"
    assert first["lights"]["ceiling"]["on"] is False
    assert last == {"page_id": 9, "lights": {"ceiling": {**hass_registry.light_state(on), "missing": False}}}, "only the last of those held back"


def test_a_lamp_says_which_whites_it_has_and_its_colour() -> None:
    def stands(**attributes: object) -> dict:
        return hass_registry.light_state({"state": "on", "attributes": {"supported_color_modes": ["color_temp", "hs"], **attributes}})

    named = stands(min_color_temp_kelvin=2202, max_color_temp_kelvin=6535, hs_color=[30.04, 65.55])
    assert (named["kelvin_min"], named["kelvin_max"], named["hs"]) == (2202, 6535, [30.0, 65.5])
    assert (stands()["kelvin_min"], stands()["kelvin_max"]) == hass_registry.DEFAULT_KELVIN, "Home Assistant's own when the lamp names none"
    for odd in ("warm", True, 50, 99999):
        assert stands(min_color_temp_kelvin=odd)["kelvin_min"] == hass_registry.DEFAULT_KELVIN[0], odd
    white = hass_registry.light_state({"state": "on", "attributes": {"supported_color_modes": ["brightness"]}})
    assert white["kelvin_min"] is None and white["hs"] is None
