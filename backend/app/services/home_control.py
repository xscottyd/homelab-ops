"""Telling open home pages when Home Assistant state changes.

The Home page is read-only. Changes travel back as a ``home`` event on the
board's stream for the lamp, thermostat, sensor, cover, scene, script or
switch placed on a page: the WebSocket listener (``hass_ws``) hands every
state change to ``touched``. This module also parses what stands on a page
for the read-only routes; nothing here calls a Home Assistant service.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from sqlalchemy import select

from ..db import db_session
from ..models import Page
from . import hass_covers, hass_registry, hass_sensors, hass_switches
from .sse import board_topic, hub

#: The floor between two ``home`` events of one page; the last change always goes out.
PUSH_INTERVAL = 0.25
#: How long the map of lamps to pages is kept at most, for pages that came in by an import.
MAP_SECONDS = 60


def climate_view(thermostat: dict[str, Any], sensor: dict[str, Any] | None, wanted: dict[str, Any] | None) -> dict[str, Any]:
    """What a page shows of a thermostat: its own state, the room read by the sensor it names when that one answers.

    A sensor that is gone or not answering does not leave the page without a
    reading: the thermostat's own is shown, and ``sensor.state`` says why.
    """
    view = {**thermostat, "missing": False, "reading": thermostat.get("current"), "sensor": None}
    if wanted:
        named = (sensor or {}).get("name") or wanted.get("name") or wanted.get("entity_id", "")
        if sensor is not None and not sensor.get("unavailable") and sensor.get("current") is not None:
            view["reading"] = sensor["current"]
            view["sensor"] = {"name": named, "state": "ok"}
        else:
            view["sensor"] = {"name": named, "state": "missing" if sensor is None else "unavailable"}
    return view


# ---------------------------------------------------------------------------
# Telling open pages
# ---------------------------------------------------------------------------


#: (board, page, element, kind, for a thermostat: its entity and the sensor it names)
Spot = tuple[int, int, str, str, dict[str, Any]]
#: The domains whose changes a home page shows.
WATCHED = ("light.", "climate.", "sensor.", "binary_sensor.", "cover.", "scene.", "script.", "switch.", "input_boolean.")
#: The elements that show sensors, and where in each the sensors stand.
SENSOR_KINDS = ("contact", "contacts", "reading", "readings")
#: The elements that set off scenes and scripts or switch switches: one, or a card of several.
ACTION_KINDS = ("scene", "scenes", "switch", "switches")


def actions_of(element: dict[str, Any]) -> list[dict[str, Any]]:
    """Every scene, script or switch an element of ``ACTION_KINDS`` names, as it names them."""
    if element.get("type") in ("scene", "switch"):
        return [element]
    if element.get("type") in ("scenes", "switches"):
        return [one for one in element.get("sensors") or [] if isinstance(one, dict)]
    return []


#: The elements that show covers: one, or a card of several.
COVER_KINDS = ("cover", "covers")


def covers_of(element: dict[str, Any]) -> list[dict[str, Any]]:
    """Every cover an element of ``COVER_KINDS`` names, as it names them."""
    if element.get("type") == "cover":
        return [element]
    if element.get("type") == "covers":
        return [one for one in element.get("sensors") or [] if isinstance(one, dict)]
    return []


def sensors_of(element: dict[str, Any]) -> list[dict[str, Any]]:
    """Every sensor an element of ``SENSOR_KINDS`` names, as it names them (registry id, entity id, name)."""
    kind = element.get("type")
    if kind == "contact":
        return [element]
    if kind == "contacts":
        return [one for one in element.get("sensors") or [] if isinstance(one, dict)]
    if kind == "reading":
        return [one for one in (element.get("temperature"), element.get("humidity")) if isinstance(one, dict)]
    if kind == "readings":
        return [one for row in element.get("rows") or [] if isinstance(row, dict)
                for one in (row.get("temperature"), row.get("humidity")) if isinstance(one, dict)]
    return []


class HomeLive:
    """Which lamp and thermostat stands on which home page, and a ``home`` event when one of them changes."""

    def __init__(self) -> None:
        #: integration -> (registry it was built with, when, entity -> spots)
        self._map: dict[int, tuple[Any, float, dict[str, list[Spot]]]] = {}
        #: (board, page) -> kind ("lights", "climates") -> element -> how it stands, waiting to go out
        self._pending: dict[tuple[int, int], dict[str, dict[str, dict[str, Any]]]] = {}
        self._last: dict[tuple[int, int], float] = {}
        self._scheduled: set[tuple[int, int]] = set()

    def forget(self, integration_id: int | None = None) -> None:
        """Say that the lamps on the pages changed (a page was saved); others are found within ``MAP_SECONDS``."""
        if integration_id is None:
            self._map.clear()
        else:
            self._map.pop(integration_id, None)

    def reset(self) -> None:
        """Everything forgotten, as after a restart; for tests, whose integrations all start at 1."""
        self._map.clear()
        self._pending.clear()
        self._last.clear()
        self._scheduled.clear()

    def _watchers(self, integration_id: int, cache: dict[str, Any]) -> dict[str, list[Spot]]:
        """Read once per integration and kept until a page or the registry changes.

        An entity is listed under the id it was placed with and under the one
        its registry id has now, so one renamed in Home Assistant keeps its
        page current. A thermostat is listed under its own entity and under
        the sensor it reads its room by.
        """
        registry = cache.get("hass_registry")
        kept = self._map.get(integration_id)
        now = time.monotonic()
        if kept is not None and kept[0] is registry and now - kept[1] < MAP_SECONDS:
            return kept[2]
        renamed = {str(entry.get("id")): str(entry.get("entity_id")) for entry in (registry[1] if registry else []) if entry.get("id")}

        def names(thing: dict[str, Any]) -> set[str]:
            return {str(thing.get("entity_id") or ""), renamed.get(str(thing.get("rid")), "")} - {""}

        found: dict[str, list[Spot]] = {}
        # Which power sensor belongs to which switch, by their device.
        states_now = cache.get("hass_states") or cache.get("hass_demo_states") or {}
        watts = hass_switches.powers(registry[1] if registry else hass_registry.demo_registry()[0], states_now) if states_now else {}
        device_of = {str(entry.get("entity_id")): str(entry.get("device_id") or "") for entry in (registry[1] if registry else hass_registry.demo_registry()[0])}
        metered = {entity_id: watts[device] for entity_id, device in device_of.items() if device and device in watts and entity_id.split(".", 1)[0] in hass_switches.SWITCHES}
        with db_session() as db:
            for page in db.scalars(select(Page).where(Page.kind == "home")):
                home = page.home or {}
                if home.get("integration_id") != integration_id:
                    continue
                for element in home.get("elements") or []:
                    if isinstance(element, dict) and element.get("type") in ACTION_KINDS:
                        # Told by the entity id it was placed with; a switch also when its device's power changes.
                        for shown in actions_of(element):
                            placed = str(shown.get("entity_id") or "")
                            for entity_id in names(shown):
                                found.setdefault(entity_id, []).append((page.board_id, page.id, placed, "actions", {}))
                                meter = metered.get(entity_id)
                                if meter:
                                    found.setdefault(meter, []).append((page.board_id, page.id, placed, "actions", {"power": True}))
                        continue
                    if isinstance(element, dict) and element.get("type") in COVER_KINDS:
                        # A cover is told by the entity id it was placed with, as a sensor is.
                        for shown in covers_of(element):
                            placed = str(shown.get("entity_id") or "")
                            for entity_id in names(shown):
                                found.setdefault(entity_id, []).append((page.board_id, page.id, placed, "covers", {}))
                        continue
                    if isinstance(element, dict) and element.get("type") in SENSOR_KINDS:
                        # A sensor is told by the entity id it was placed with: the page keeps its sensors by that.
                        for shown in sensors_of(element):
                            placed = str(shown.get("entity_id") or "")
                            for entity_id in names(shown):
                                found.setdefault(entity_id, []).append((page.board_id, page.id, placed, "sensors", {}))
                        continue
                    if not isinstance(element, dict) or element.get("type") not in ("light", "climate"):
                        continue
                    if element["type"] == "light":
                        for entity_id in names(element):
                            found.setdefault(entity_id, []).append((page.board_id, page.id, str(element.get("id")), "lights", {}))
                        continue
                    climate = renamed.get(str(element.get("rid")), "") or str(element.get("entity_id") or "")
                    sensor = element.get("sensor") if isinstance(element.get("sensor"), dict) else None
                    reading = {**sensor, "entity_id": renamed.get(str(sensor.get("rid")), "") or str(sensor.get("entity_id") or "")} if sensor else None
                    spot = (page.board_id, page.id, str(element.get("id")), "climates", {"climate": climate, "sensor": reading})
                    for entity_id in names(element) | (names(sensor) if sensor else set()):
                        found.setdefault(entity_id, []).append(spot)
        self._map[integration_id] = (registry, now, found)
        return found

    def touched(self, integration_id: int, cache: dict[str, Any], entity_id: str, state: dict[str, Any]) -> None:
        """A lamp, a thermostat or its sensor changed: the pages hear of it, at most every ``PUSH_INTERVAL``.

        Anything else is not even looked up: a house sends dozens of changes a second.
        """
        if not entity_id.startswith(WATCHED):
            return
        spots = self._watchers(integration_id, cache).get(entity_id)
        if not spots:
            return
        touched_pages: list[tuple[int, int]] = []
        for board_id, page_id, element_id, kind, extra in spots:
            if kind == "lights":
                stands = {**hass_registry.light_state(state), "missing": False}
            elif kind == "sensors":
                stands = hass_sensors.live(entity_id, state)
            elif kind == "covers":
                stands = {**hass_covers.cover_state(state), "missing": False}
            elif kind == "actions" and extra.get("power"):
                stands = {"power": hass_switches._power_of(entity_id, {entity_id: state}), "missing": False}
            elif kind == "actions":
                stands = {**hass_switches.action_state(entity_id, state), "missing": False}
            else:
                stands = self._climate(cache, extra, entity_id, state)
            key = (board_id, page_id)
            self._pending.setdefault(key, {}).setdefault(kind, {})[element_id] = stands
            if key not in touched_pages:
                touched_pages.append(key)
        # Once per page, after all its spots: a sensor on two cards of one page is one event, not two.
        for key in touched_pages:
            self._schedule(key)

    @staticmethod
    def _climate(cache: dict[str, Any], extra: dict[str, Any], entity_id: str, state: dict[str, Any]) -> dict[str, Any]:
        """A thermostat as its page shows it, from the live states: the one that changed, and its partner."""
        states = cache.get("hass_states") or cache.get("hass_demo_states") or {}
        registry = cache.get("hass_registry")
        unit = registry[5] if registry and len(registry) > 5 else "°C"
        climate = state if entity_id == extra["climate"] else states.get(extra["climate"])
        wanted = extra.get("sensor")
        sensor_state = None
        if wanted:
            found = state if entity_id == wanted.get("entity_id") else states.get(wanted.get("entity_id", ""))
            sensor_state = hass_registry.sensor_state(found) if found is not None else None
        return climate_view(hass_registry.climate_state(climate, unit), sensor_state, wanted)

    def _schedule(self, key: tuple[int, int]) -> None:
        if key in self._scheduled:
            return
        wait = self._last.get(key, 0.0) + PUSH_INTERVAL - time.monotonic()
        if wait <= 0:
            self._flush(key)
            return
        self._scheduled.add(key)
        try:
            asyncio.get_running_loop().call_later(wait, self._flush, key)
        except RuntimeError:
            # No loop (a test calling straight in): send now rather than never.
            self._flush(key)

    def _flush(self, key: tuple[int, int]) -> None:
        self._scheduled.discard(key)
        news = self._pending.pop(key, None)
        if not news:
            return
        self._last[key] = time.monotonic()
        board_id, page_id = key
        hub.publish(board_topic(board_id), "home", {"page_id": page_id, **news})


home_live = HomeLive()
