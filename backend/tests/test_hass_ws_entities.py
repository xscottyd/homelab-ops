"""Home Assistant WebSocket listener: selected entities stay bounded offline.

The live Home Assistant version is not available during this slice, so the
existing ``get_states`` + ``subscribe_events`` flow is kept and exercised with
synthetic WebSocket frames. The listener only refreshes a widget when a state
change names an entity that a widget's options actually select.
"""

from __future__ import annotations

import json
import types

import pytest

from app.services import hass_ws
from app.services.hass_ws import HassListener, watched_entities

INTEGRATION = 1


def frame(**message: object) -> str:
    return json.dumps(message)


def auth_frames() -> list[str]:
    return [frame(type="auth_required"), frame(type="auth_ok")]


def state(entity_id: str, value: str) -> dict:
    return {"entity_id": entity_id, "state": value, "attributes": {}}


def initial_states(rows: list[dict]) -> str:
    return frame(id=1, type="result", result=rows)


def state_event(entity_id: str, value: str) -> dict:
    return {
        "id": 2,
        "type": "event",
        "event": {"data": {"entity_id": entity_id, "new_state": state(entity_id, value)}},
    }


class FakeSocket:
    """Just enough of a websockets connection for the listener session."""

    def __init__(self, frames: list[str]) -> None:
        self.frames = list(frames)
        self.sent: list[dict] = []

    async def recv(self) -> str:
        assert self.frames, "the handshake asked for a frame that was not there"
        return self.frames.pop(0)

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    def __aiter__(self) -> FakeSocket:
        return self

    async def __anext__(self) -> str:
        if not self.frames:
            raise StopAsyncIteration
        return self.frames.pop(0)


def quiet_home_live(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hass_ws, "home_live", types.SimpleNamespace(touched=lambda *args: None))


async def run_session(listener: HassListener, frames: list[str], cache: dict | None = None) -> FakeSocket:
    socket = FakeSocket(frames)
    await listener._session(INTEGRATION, socket, {"url": "http://ha.example.com:8123", "token": "t"}, cache if cache is not None else {})
    return socket


async def test_initial_state_is_preserved_and_no_refresh_is_scheduled(monkeypatch: pytest.MonkeyPatch) -> None:
    quiet_home_live(monkeypatch)
    listener = HassListener()
    listener._watch_map[INTEGRATION] = {"sensor.watched": [5]}
    touched: list[tuple] = []
    monkeypatch.setattr(listener, "_touch", lambda *args: touched.append(args))
    cache: dict = {}
    socket = await run_session(listener, [
        *auth_frames(),
        initial_states([state("sensor.watched", "21.5"), state("sensor.other", "1")]),
    ], cache)
    assert cache["hass_states"]["sensor.watched"]["state"] == "21.5"
    assert cache["hass_states"]["sensor.other"]["state"] == "1"
    assert touched == []
    assert [one["type"] for one in socket.sent] == ["auth", "get_states", "subscribe_events"]


async def test_an_unrelated_entity_update_neither_mutates_watched_state_nor_schedules_a_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    quiet_home_live(monkeypatch)
    listener = HassListener()
    listener._watch_map[INTEGRATION] = {"sensor.watched": [5]}
    touched: list[tuple] = []
    spawned: list[object] = []
    monkeypatch.setattr(listener, "_touch", lambda *args: touched.append(args))
    monkeypatch.setattr(hass_ws, "spawn", lambda factory: spawned.append(factory))
    cache = {"hass_states": {"sensor.watched": state("sensor.watched", "21.5")}}
    listener.handle_message(INTEGRATION, cache, state_event("sensor.other", "99"))
    assert cache["hass_states"]["sensor.watched"]["state"] == "21.5"
    assert cache["hass_states"]["sensor.other"]["state"] == "99"
    assert touched == [] and spawned == []


async def test_an_update_for_a_watched_entity_schedules_one_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    quiet_home_live(monkeypatch)
    listener = HassListener()
    listener._watch_map[INTEGRATION] = {"sensor.watched": [5]}
    spawned: list[object] = []
    monkeypatch.setattr(hass_ws, "spawn", lambda factory: spawned.append(factory))
    cache = {"hass_states": {"sensor.watched": state("sensor.watched", "21.5")}}
    listener.handle_message(INTEGRATION, cache, state_event("sensor.watched", "22.0"))
    assert cache["hass_states"]["sensor.watched"]["state"] == "22.0"
    assert len(spawned) == 1


async def test_reconnect_clears_stale_hass_states_and_reloads(monkeypatch: pytest.MonkeyPatch) -> None:
    quiet_home_live(monkeypatch)
    listener = HassListener()
    listener._watch_map[INTEGRATION] = {}
    cache: dict = {}
    await run_session(listener, [*auth_frames(), initial_states([state("sensor.a", "1"), state("sensor.b", "2")])], cache)
    assert set(cache["hass_states"]) == {"sensor.a", "sensor.b"}
    await run_session(listener, [*auth_frames(), initial_states([state("sensor.a", "1")])], cache)
    assert set(cache["hass_states"]) == {"sensor.a"}, "an entity gone from Home Assistant must not linger"
    assert cache["hass_states"]["sensor.a"]["state"] == "1"


def test_watched_entities_strips_labels_and_drops_duplicates() -> None:
    assert watched_entities({
        "entity_id": "sensor.one",
        "entity_ids": "light.a\nlight.a | Kitchen\nlight.b\n\nlight.b\n",
    }) == ["sensor.one", "light.a", "light.b"]


def test_absent_or_empty_entity_selection_is_safe() -> None:
    assert watched_entities({}) == []
    assert watched_entities({"entity_id": "", "entity_ids": None}) == []


def test_a_widget_listing_an_entity_twice_is_registered_once(monkeypatch: pytest.MonkeyPatch) -> None:
    listener = HassListener()
    widgets = [types.SimpleNamespace(id=11, options={"entity_ids": "light.a\nlight.a | Kitchen\nlight.b"})]

    class FakeResult:
        def __iter__(self):
            return iter(widgets)

    class FakeDB:
        def scalars(self, *_args: object):
            return FakeResult()

    class FakeSession:
        def __enter__(self) -> FakeDB:
            return FakeDB()

        def __exit__(self, *_args: object) -> bool:
            return False

    monkeypatch.setattr(hass_ws, "db_session", lambda: FakeSession())
    assert listener._watchers(INTEGRATION) == {"light.a": [11], "light.b": [11]}


def test_widgets_without_entity_options_do_not_break_the_watch_map(monkeypatch: pytest.MonkeyPatch) -> None:
    listener = HassListener()
    widgets = [
        types.SimpleNamespace(id=12, options=None),
        types.SimpleNamespace(id=13, options={}),
        types.SimpleNamespace(id=14, options={"entity_ids": " \n\t", "entity_id": ""}),
    ]

    class FakeResult:
        def __iter__(self):
            return iter(widgets)

    class FakeDB:
        def scalars(self, *_args: object):
            return FakeResult()

    class FakeSession:
        def __enter__(self) -> FakeDB:
            return FakeDB()

        def __exit__(self, *_args: object) -> bool:
            return False

    monkeypatch.setattr(hass_ws, "db_session", lambda: FakeSession())
    assert listener._watchers(INTEGRATION) == {}
