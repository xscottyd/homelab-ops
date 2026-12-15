"""Shutters, blinds and awnings on a home page are read-only.

What a cover can do (Home Assistant's features), what a page keeps of a
cover and of a card of them with positions of its own, and that the
dedicated POST mutation route is gone and reaches nothing in Home
Assistant. The demo house of ``hass_registry`` stands in for a real one,
and respx for its REST API.
"""

from __future__ import annotations

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.services import hass_covers, hass_registry, home
from app.services.collector import collector
from app.services.home_control import home_live
from app.services.sse import board_topic, hub

from .conftest import CSRF, create_user, login, setup_admin
from .test_home_page import _board, _demo_page, _hass, _made
from .test_home_switch import _drain

TERRACE = {"rid": "r-cover-terrace", "entity_id": "cover.living_room_terrace", "name": "Living room terrace"}
KITCHEN = {"rid": "r-cover-kitchen", "entity_id": "cover.kitchen", "name": "Kitchen"}
OFFICE = {"rid": "r-cover-office", "entity_id": "cover.office_blind", "name": "Office blind"}
GARAGE = {"rid": "r-cover-garage", "entity_id": "cover.garage_door", "name": "Garage door"}
GUEST = {"rid": "r-cover-guest", "entity_id": "cover.guest_room", "name": "Guest room"}
GONE = {"rid": "r-gone", "entity_id": "cover.thrown_away", "name": "Old shutter"}
ELEMENTS = [
    {"id": "terrace", "type": "cover", "x": 16, "y": 16, **TERRACE, "style": "pill"},
    {"id": "office", "type": "cover", "x": 16, "y": 72, **OFFICE, "style": "tilt"},
    {"id": "garage", "type": "cover", "x": 16, "y": 128, **GARAGE, "style": "tile"},
    {"id": "down", "type": "covers", "x": 400, "y": 16, "style": "group", "title": "Downstairs", "sensors": [TERRACE, KITCHEN, GUEST, GONE]},
    {"id": "all", "type": "covers", "x": 400, "y": 300, "style": "scenes", "title": "", "sensors": [TERRACE, KITCHEN],
     "scenes": [{"name": "Morning", "position": 100}, {"name": "Shade", "position": 30}]},
]


def _covers_page(client: TestClient) -> tuple[dict, dict, dict]:
    board, hass, page = _demo_page(client)
    saved = client.put(f"/api/v1/pages/{page['id']}/home", json={"elements": ELEMENTS}, headers=CSRF)
    assert saved.status_code == 200, saved.text
    return board, hass, page


# ---------------------------------------------------------------------------
# What a cover can do
# ---------------------------------------------------------------------------


def test_a_cover_says_where_it_stands_and_what_it_lets_one_do() -> None:
    def stands(value: str, features: int, **attributes: object) -> dict:
        return hass_covers.cover_state({"state": value, "attributes": {"supported_features": features, **attributes}})

    shutter = stands("closing", 15, current_position=70.4)
    assert (shutter["position"], shutter["moving"], shutter["settable"], shutter["stoppable"], shutter["tiltable"]) == (70, "down", True, True, False)
    blind = stands("open", 255, current_position=100, current_tilt_position="45")
    assert (blind["tilt"], blind["tiltable"]) == (45, True)
    door = stands("closed", 3)
    assert (door["position"], door["settable"], door["can_open"], door["can_close"]) == (0, False, True, True), "no position: closed is 0"
    assert stands("opening", 3)["position"] == 0 and stands("opening", 3)["moving"] == "up"
    assert stands("open", 3)["position"] == 100
    gone = hass_covers.cover_state({"state": "unavailable", "attributes": {}})
    assert (gone["unavailable"], gone["position"]) == (True, None)
    assert stands("open", 15, current_position=140)["position"] == 100


def test_covers_are_offered_with_their_class_and_nothing_hidden() -> None:
    entities, devices, areas, states = hass_registry.demo_registry()
    offered = {one["entity_id"]: one for one in hass_covers.pick_covers(entities, devices, areas, states)}
    assert "cover.old_shutter" not in offered
    assert offered["cover.office_blind"]["device_class"] == "blind" and offered["cover.kitchen"]["area"] == "Kitchen"
    assert len(offered) == 6


# ---------------------------------------------------------------------------
# What a page keeps and reads
# ---------------------------------------------------------------------------


def test_a_page_keeps_a_cover_and_a_card_of_them_with_positions_of_its_own() -> None:
    kept = home.clean_element({"id": "a", "type": "cover", "x": 0, "y": 0, **OFFICE, "style": "venetian", "label": "Study"})
    assert kept == {"id": "a", "type": "cover", "x": 0, "y": 0, **OFFICE, "style": "pill", "label": "Study"}
    assert home.clean_element({"id": "a", "type": "cover", "x": 0, "y": 0, "rid": "r", "entity_id": "light.ceiling"}) is None
    many = [{"rid": f"r{i}", "entity_id": f"cover.c{i}", "name": f"C{i}"} for i in range(30)]
    card = home.clean_element({"id": "a", "type": "covers", "x": 0, "y": 0, "style": "scenes", "sensors": [many[0], many[0], *many[1:]],
                               "scenes": [{"name": " Morning ", "position": 100.4}, {"name": "", "position": 10}, {"name": "Shade", "position": True},
                                          {"name": "Night", "position": -20}, *({"name": f"S{i}", "position": i} for i in range(10))]})
    assert card is not None and len(card["sensors"]) == 24 and card["sensors"][1]["entity_id"] == "cover.c1"
    assert card["scenes"][:2] == [{"name": "Morning", "position": 100}, {"name": "Night", "position": 0}] and len(card["scenes"]) == 6
    group = home.clean_element({"id": "a", "type": "covers", "x": 0, "y": 0, "style": "group", "sensors": many[:2], "scenes": [{"name": "X", "position": 1}]})
    assert group is not None and "scenes" not in group, "a group has no positions of its own"
    plain = home.clean_element({"id": "a", "type": "covers", "x": 0, "y": 0, "style": "scenes", "sensors": many[:2]})
    assert plain is not None and plain["scenes"] == list(home.DEFAULT_SCENES)
    assert home.clean_element({"id": "a", "type": "covers", "x": 0, "y": 0, "sensors": []}) is None


def test_a_page_reads_its_covers_by_the_ids_they_were_placed_with(client: TestClient) -> None:
    setup_admin(client)
    _board_, _hass_, page = _covers_page(client)
    covers = client.get(f"/api/v1/pages/{page['id']}/home").json()["covers"]
    assert set(covers) == {"cover.living_room_terrace", "cover.office_blind", "cover.garage_door", "cover.kitchen", "cover.guest_room", "cover.thrown_away"}
    assert covers["cover.thrown_away"] == {"missing": True}
    assert (covers["cover.kitchen"]["position"], covers["cover.office_blind"]["tilt"]) == (45, 45)


# ---------------------------------------------------------------------------
# The removed mutation route and permissions
# ---------------------------------------------------------------------------


@respx.mock
@pytest.mark.parametrize("body", [{"position": 40}, {"action": "open"}, {"tilt": 80}, {"scene": 1}])
def test_the_cover_mutation_route_is_gone_and_never_reaches_home_assistant(client: TestClient, monkeypatch, body: dict) -> None:
    every = respx.route().mock(return_value=httpx.Response(200, json=[]))
    entities, devices, areas, states = hass_registry.demo_registry()

    async def ask(config, commands):
        return [entities, devices, areas, {"unit_system": {"temperature": "°C"}}] + ([list(states.values())] if len(commands) > 4 else [])

    monkeypatch.setattr(hass_registry, "_ask", ask)
    setup_admin(client)
    page = _made(client, _board(client), _hass(client)["id"])
    saved = client.put(f"/api/v1/pages/{page['id']}/home", json={"elements": ELEMENTS}, headers=CSRF)
    assert saved.status_code == 200, saved.text
    answer = client.post(f"/api/v1/pages/{page['id']}/home/covers/terrace", json=body, headers=CSRF)
    assert answer.status_code in (404, 405), answer.text
    assert every.called is False, "a removed route must not reach Home Assistant"


def test_only_those_who_arrange_the_page_are_offered_covers(client: TestClient) -> None:
    setup_admin(client)
    board, _hass_, page = _covers_page(client)
    kim = create_user(client, "kim")
    member = TestClient(client.app)
    login(member, "kim", "another-long-password")
    client.put(f"/api/v1/boards/{board['slug']}/shares", json={"shares": [{"user_id": kim["id"], "level": "view"}]}, headers=CSRF)
    assert member.get(f"/api/v1/pages/{page['id']}/home/covers").status_code == 403, "the offer is for who arranges"
    assert client.get(f"/api/v1/pages/{page['id']}/home/covers").json()["problem"] is None


def test_a_page_hears_when_a_cover_moves(client: TestClient) -> None:
    setup_admin(client)
    board, hass, page = _covers_page(client)
    client.get(f"/api/v1/pages/{page['id']}/home")
    cache = collector._caches[hass["id"]]
    listener = hub.subscribe({board_topic(board["id"])})
    try:
        home_live.touched(hass["id"], cache, "cover.kitchen",
                          {"entity_id": "cover.kitchen", "state": "opening", "attributes": {"supported_features": 15, "current_position": 52}})
        events = _drain(listener)
    finally:
        hub.unsubscribe(listener)
    assert [list(event["covers"]) for event in events] == [["cover.kitchen"]], "on two cards of one page: one event"
    kitchen = events[0]["covers"]["cover.kitchen"]
    assert (kitchen["position"], kitchen["moving"], kitchen["missing"]) == (52, "up", False) and "name" not in kitchen
