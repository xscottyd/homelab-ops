"""Scenes, scripts and switches on a home page are read-only.

What is offered (a Hue scene with its room, a script that runs, a switch
with what its device draws), what a page keeps of each of the four elements,
and that their dedicated POST routes are gone and reach nothing in Home
Assistant. The demo house stands in for a real one, and respx for its REST API.
"""

from __future__ import annotations

import datetime as dt

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.services import hass_registry, hass_switches, home
from app.services.collector import collector
from app.services.home_control import home_live
from app.services.sse import board_topic, hub

from .clock import midday  # noqa: F401 - a fixture, used by name
from .conftest import CSRF, create_user, login, setup_admin
from .test_home_page import _board, _demo_page, _hass, _made
from .test_home_switch import _drain

COZY = {"rid": "r-scene-cozy", "entity_id": "scene.living_room_cozy", "name": "Cozy"}
CINEMA = {"rid": "r-scene-cinema", "entity_id": "scene.living_room_cinema", "name": "Cinema"}
ROUTINE = {"rid": "r-script-night", "entity_id": "script.goodnight_routine", "name": "Good night routine"}
COFFEE = {"rid": "r-plug-coffee", "entity_id": "switch.coffee_machine", "name": "Coffee machine"}
ROUTER = {"rid": "r-plug-router", "entity_id": "switch.router", "name": "Router"}
GUESTS = {"rid": "r-guests", "entity_id": "input_boolean.guests", "name": "Guests here"}
DARK = {"rid": "r-garden-light", "entity_id": "switch.garden_light", "name": "Garden light"}
GONE = {"rid": "r-gone", "entity_id": "switch.thrown_away", "name": "Old plug"}
ELEMENTS = [
    {"id": "cozy", "type": "scene", "x": 16, "y": 16, **COZY, "style": "tile", "colour": "sunset"},
    {"id": "routine", "type": "scene", "x": 16, "y": 140, **ROUTINE, "style": "pill"},
    {"id": "room", "type": "scenes", "x": 300, "y": 16, "style": "bar", "title": "Living room", "sensors": [COZY, CINEMA]},
    {"id": "coffee", "type": "switch", "x": 16, "y": 200, **COFFEE, "style": "outlet"},
    {"id": "router", "type": "switch", "x": 16, "y": 340, **ROUTER, "style": "toggle", "confirm": True},
    {"id": "office", "type": "switches", "x": 300, "y": 200, "title": "Office", "sensors": [COFFEE, GUESTS, DARK, GONE]},
]


def _page(client: TestClient) -> tuple[dict, dict, dict]:
    board, hass, page = _demo_page(client)
    saved = client.put(f"/api/v1/pages/{page['id']}/home", json={"elements": ELEMENTS}, headers=CSRF)
    assert saved.status_code == 200, saved.text
    return board, hass, page


# ---------------------------------------------------------------------------
# What is offered
# ---------------------------------------------------------------------------


def test_scenes_come_with_their_room_and_when_they_were_last_set_off_and_scripts_with_whether_they_run() -> None:
    entities, devices, areas, states = hass_registry.demo_registry()
    offered = {one["entity_id"]: one for one in hass_switches.pick_actions(entities, devices, areas, states, hass_switches.TRIGGERS)}
    assert offered["scene.living_room_cozy"]["area"] == "Living room", "a Hue scene names its room"
    assert offered["scene.goodnight"]["area"] == ""
    assert offered["scene.living_room_cinema"]["last"] is None, "never set off"
    assert dt.datetime.now(dt.UTC).timestamp() * 1000 - offered["scene.living_room_cozy"]["last"] == pytest.approx(10 * 60_000, abs=60_000)
    assert (offered["script.goodnight_routine"]["running"], offered["script.evening_shutters"]["running"]) == (True, False)
    assert not any(one.startswith("switch.") for one in offered)


def test_switches_and_helpers_come_with_what_their_device_draws() -> None:
    entities, devices, areas, states = hass_registry.demo_registry()
    offered = {one["entity_id"]: one for one in hass_switches.pick_actions(entities, devices, areas, states, hass_switches.SWITCHES)}
    assert "switch.old_plug" not in offered and "scene.goodnight" not in offered
    coffee = offered["switch.coffee_machine"]
    assert (coffee["on"], coffee["power"], coffee["energy_entity"], coffee["device_class"]) == (True, 1240.0, "sensor.coffee_machine_energy", "outlet")
    assert offered["switch.garden_pump"]["power"] is None and offered["switch.garden_pump"]["power_entity"] is None
    assert (offered["input_boolean.guests"]["on"], offered["switch.garden_light"]["unavailable"]) == (True, True)
    kilowatts = hass_switches._power_of("sensor.x", {"sensor.x": {"state": "1.5", "attributes": {"unit_of_measurement": "kW"}}})
    assert kilowatts == 1500.0


# ---------------------------------------------------------------------------
# What a page keeps and reads
# ---------------------------------------------------------------------------


def test_a_page_keeps_scenes_and_switches_of_their_own_kind() -> None:
    tile = home.clean_element({"id": "a", "type": "scene", "x": 0, "y": 0, **COZY, "style": "tile", "colour": "sunset", "confirm": True})
    assert tile == {"id": "a", "type": "scene", "x": 0, "y": 0, **COZY, "style": "tile", "colour": "sunset"}, "a scene is not asked before"
    assert "colour" not in home.clean_element({"id": "a", "type": "scene", "x": 0, "y": 0, **COZY, "colour": "plaid"})  # type: ignore[operator]
    assert home.clean_element({"id": "a", "type": "scene", "x": 0, "y": 0, **COFFEE}) is None, "a switch is no scene"
    assert home.clean_element({"id": "a", "type": "switch", "x": 0, "y": 0, **COZY}) is None
    plug = home.clean_element({"id": "a", "type": "switch", "x": 0, "y": 0, **ROUTER, "style": "lever", "confirm": True})
    assert plug is not None and (plug["style"], plug["confirm"]) == ("pill", True)
    assert "confirm" not in home.clean_element({"id": "a", "type": "switch", "x": 0, "y": 0, **ROUTER, "confirm": "yes"})  # type: ignore[operator]
    many = [{"rid": f"r{i}", "entity_id": f"switch.s{i}", "name": f"S{i}"} for i in range(30)]
    card = home.clean_element({"id": "a", "type": "switches", "x": 0, "y": 0, "sensors": [many[0], many[0], COZY, *many[1:]], "confirm": True})
    assert card is not None and len(card["sensors"]) == 24 and card["sensors"][1]["entity_id"] == "switch.s1" and card["confirm"] is True
    room = home.clean_element({"id": "a", "type": "scenes", "x": 0, "y": 0, "style": "carousel", "sensors": [COZY, ROUTINE]})
    assert room is not None and room["style"] == "bar" and [one["entity_id"] for one in room["sensors"]] == ["scene.living_room_cozy", "script.goodnight_routine"]
    assert home.clean_element({"id": "a", "type": "scenes", "x": 0, "y": 0, "sensors": [COFFEE]}) is None


def test_a_page_reads_its_scenes_and_switches_by_the_ids_they_were_placed_with(client: TestClient) -> None:
    setup_admin(client)
    _board_, _hass_, page = _page(client)
    actions = client.get(f"/api/v1/pages/{page['id']}/home").json()["actions"]
    assert set(actions) == {"scene.living_room_cozy", "scene.living_room_cinema", "script.goodnight_routine", "switch.coffee_machine", "switch.router",
                            "input_boolean.guests", "switch.garden_light", "switch.thrown_away"}
    assert actions["switch.thrown_away"] == {"missing": True}
    assert actions["switch.coffee_machine"]["power"] == 1240.0


# ---------------------------------------------------------------------------
# The removed mutation routes and permissions
# ---------------------------------------------------------------------------


@respx.mock
@pytest.mark.parametrize(("route", "element", "body"), [
    ("scenes", "cozy", {}),
    ("scenes", "coffee", {}),
    ("switches", "coffee", {"on": False}),
    ("switches", "cozy", {"on": True}),
])
def test_the_scene_and_switch_mutation_routes_are_gone_and_never_reach_home_assistant(
    client: TestClient, monkeypatch, route: str, element: str, body: dict,
) -> None:
    every = respx.route().mock(return_value=httpx.Response(200, json=[]))
    entities, devices, areas, states = hass_registry.demo_registry()

    async def ask(config, commands):
        return [entities, devices, areas, {"unit_system": {"temperature": "°C"}}] + ([list(states.values())] if len(commands) > 4 else [])

    monkeypatch.setattr(hass_registry, "_ask", ask)
    setup_admin(client)
    page = _made(client, _board(client), _hass(client)["id"])
    saved = client.put(f"/api/v1/pages/{page['id']}/home", json={"elements": ELEMENTS}, headers=CSRF)
    assert saved.status_code == 200, saved.text
    answer = client.post(f"/api/v1/pages/{page['id']}/home/{route}/{element}", json=body, headers=CSRF)
    assert answer.status_code in (404, 405), answer.text
    assert every.called is False, "a removed route must not reach Home Assistant"


def test_only_those_who_arrange_the_page_are_offered_scenes_and_switches(client: TestClient) -> None:
    setup_admin(client)
    board, _hass_, page = _page(client)
    kim = create_user(client, "kim")
    member = TestClient(client.app)
    login(member, "kim", "another-long-password")
    client.put(f"/api/v1/boards/{board['slug']}/shares", json={"shares": [{"user_id": kim["id"], "level": "view"}]}, headers=CSRF)
    assert member.get(f"/api/v1/pages/{page['id']}/home/switches").status_code == 403
    assert member.get(f"/api/v1/pages/{page['id']}/home/scenes").status_code == 403
    assert len(client.get(f"/api/v1/pages/{page['id']}/home/scenes").json()["scenes"]) == 7


@pytest.mark.usefixtures("midday")
def test_what_a_switchs_device_used_today_comes_from_its_energy_statistics(client: TestClient) -> None:
    setup_admin(client)
    _board_, _hass_, page = _page(client)
    today = client.get(f"/api/v1/pages/{page['id']}/home/switches/coffee/energy").json()
    assert today["problem"] is None and isinstance(today["today"], float)
    assert client.get(f"/api/v1/pages/{page['id']}/home/switches/router/energy").json()["today"] is None, "no energy sensor"
    card = client.get(f"/api/v1/pages/{page['id']}/home/switches/office/energy", params={"member": "switch.coffee_machine"}).json()
    assert card["today"] == today["today"]
    assert client.get(f"/api/v1/pages/{page['id']}/home/switches/office/energy", params={"member": "switch.router"}).status_code == 404


def test_a_page_hears_when_a_switch_flips_and_when_its_device_draws_more(client: TestClient) -> None:
    setup_admin(client)
    board, hass, page = _page(client)
    client.get(f"/api/v1/pages/{page['id']}/home")
    cache = collector._caches[hass["id"]]
    listener = hub.subscribe({board_topic(board["id"])})
    try:
        home_live.touched(hass["id"], cache, "switch.coffee_machine", {"entity_id": "switch.coffee_machine", "state": "off", "last_changed": "2026-10-20T16:00:00+00:00"})
        home_live._last.clear()
        home_live.touched(hass["id"], cache, "sensor.coffee_machine_power", {"entity_id": "sensor.coffee_machine_power", "state": "17", "attributes": {"unit_of_measurement": "W"}})
        events = _drain(listener)
    finally:
        hub.unsubscribe(listener)
    assert [list(event["actions"]) for event in events] == [["switch.coffee_machine"], ["switch.coffee_machine"]]
    flipped, drawn = events[0]["actions"]["switch.coffee_machine"], events[1]["actions"]["switch.coffee_machine"]
    assert (flipped["on"], flipped["since"]) == (False, 1792512000000) and "name" not in flipped
    assert drawn == {"power": 17.0, "missing": False}, "the power alone, the rest stays"


def test_a_device_whose_energy_sensor_keeps_no_statistics_has_no_use_today(client: TestClient, monkeypatch) -> None:
    from app.services import hass_stats

    kept = hass_stats.demo_catalogue()
    monkeypatch.setattr(hass_stats, "demo_catalogue", lambda: {key: value for key, value in kept.items() if key != "sensor.coffee_machine_energy"})
    setup_admin(client)
    _board_, _hass_, page = _page(client)
    assert client.get(f"/api/v1/pages/{page['id']}/home/switches/coffee/energy").json() == {"today": None, "problem": None}
