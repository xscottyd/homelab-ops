"""Home pages: a free, read-only surface of Home Assistant telemetry (lamps, thermostats, covers, sensors, statistics), and what stands where on it."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Query, Request, status

from ..adapters.base import AdapterError
from ..deps import (
    CurrentUser,
    DbSession,
    OptionalUser,
    board_for_viewer_id,
    error,
    kiosk_from_request,
    require_board_id,
    require_integration,
)
from ..models import Integration, Page
from ..schemas import HomeLayoutBody
from ..services import (
    hass_covers,
    hass_registry,
    hass_sensors,
    hass_stats,
    hass_switches,
    home_control,
)
from ..services import home as home_service
from ..services.collector import collector
from ..services.home_control import home_live
from ..services.sse import board_topic, hub

router = APIRouter(prefix="/api/v1", tags=["home"])

logger = logging.getLogger("nexdeck.home")


def _home_page(db: DbSession, page_id: int) -> Page:
    page = db.get(Page, page_id)
    if page is None or page.kind != "home":
        raise error("not_found", "There is no such home page.", status.HTTP_404_NOT_FOUND)
    return page


def _problem(code: str, message: str, hint: str = "") -> dict:
    return {"code": code, "message": message, "hint": hint}


def _connection_problem(integration: Integration | None) -> dict | None:
    """What keeps a page from its connection, or None when it may ask it."""
    if integration is None or integration.kind != "homeassistant":
        return _problem("no_integration", "The Home Assistant connection of this page is gone.",
                        "Delete the page and add it again with another connection.")
    if not integration.enabled:
        return _problem("integration_disabled", f"The connection {integration.name!r} is switched off.",
                        "Switch it on under Settings, Connections.")
    return None


async def _offered(integration: Integration) -> list[dict[str, Any]]:
    _adapter, config, ctx = await collector.resolve_integration(integration.id)
    return await hass_registry.lights(config, ctx.cache, demo=collector.is_demo(integration))


async def _thermostats(integration: Integration) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    _adapter, config, ctx = await collector.resolve_integration(integration.id)
    return await hass_registry.climates(config, ctx.cache, demo=collector.is_demo(integration))


def _climate_of(element: dict[str, Any], thermostats: list[dict[str, Any]], sensors: list[dict[str, Any]]) -> dict[str, Any]:
    """How a placed thermostat stands, read by its sensor where it names one, or that it is gone."""
    found = _find(thermostats, element)
    if found is None:
        return {"missing": True}
    wanted = element.get("sensor")
    return home_control.climate_view(found, _find(sensors, wanted) if wanted else None, wanted)


async def _covers(integration: Integration) -> list[dict[str, Any]]:
    _adapter, config, ctx = await collector.resolve_integration(integration.id)
    return await hass_covers.covers(config, ctx.cache, demo=collector.is_demo(integration))


async def _actions(integration: Integration, domains: tuple[str, ...]) -> list[dict[str, Any]]:
    _adapter, config, ctx = await collector.resolve_integration(integration.id)
    return await hass_switches.offered(config, ctx.cache, domains, demo=collector.is_demo(integration))


def _placed_actions(offered: list[dict[str, Any]], elements: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """How each scene, script and switch the page names stands, by the entity id it was placed with, or that it is gone."""
    found: dict[str, dict[str, Any]] = {}
    for element in elements:
        for one in home_control.actions_of(element):
            known = _find(offered, one)
            found[one["entity_id"]] = {**known, "missing": False} if known else {"missing": True}
    return found


def _placed_covers(offered: list[dict[str, Any]], elements: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """How each cover the page names stands, by the entity id it was placed with, or that it is gone."""
    found: dict[str, dict[str, Any]] = {}
    for element in elements:
        for cover in home_control.covers_of(element):
            known = _find(offered, cover)
            found[cover["entity_id"]] = {**known, "missing": False} if known else {"missing": True}
    return found


async def _house_sensors(integration: Integration) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    _adapter, config, ctx = await collector.resolve_integration(integration.id)
    return await hass_sensors.offered(config, ctx.cache, demo=collector.is_demo(integration))


async def _placed_sensors(integration: Integration, elements: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """How each sensor the page's doors, windows and readings name stands, by the entity id it was placed with.

    A temperature carries how much it rose or fell in the last hour where Home
    Assistant keeps statistics of it; a trend that cannot be had is left out,
    not the reading.
    """
    contacts, readings = await _house_sensors(integration)
    found: dict[str, dict[str, Any]] = {}
    for element in elements:
        for sensor in home_control.sensors_of(element):
            known = _find(contacts if sensor["entity_id"].startswith("binary_sensor.") else readings, sensor)
            found[sensor["entity_id"]] = {**known, "missing": False} if known else {"missing": True}
    temperatures = [one for one in found.values() if not one["missing"] and one.get("device_class") == "temperature"]
    if temperatures:
        _adapter, config, ctx = await collector.resolve_integration(integration.id)
        try:
            catalogue = await hass_stats.catalogue(config, ctx.cache, demo=collector.is_demo(integration))
            wanted = [{**one, "kind": hass_stats.kind_of(catalogue.get(one["entity_id"])) or "", "source": "statistics" if catalogue.get(one["entity_id"]) else ""}
                      for one in temperatures]
            rose = await hass_stats.trends(config, ctx.cache, wanted, demo=collector.is_demo(integration))
        except AdapterError:
            rose = {}
        for placed, one in found.items():
            if not one["missing"] and one["entity_id"] in rose:
                found[placed] = {**one, "trend": rose[one["entity_id"]]}
    return found


async def _sensors(integration: Integration) -> list[dict[str, Any]]:
    _adapter, config, ctx = await collector.resolve_integration(integration.id)
    return await hass_stats.sensors(config, ctx.cache, demo=collector.is_demo(integration))


def _viewed(db: DbSession, page_id: int, request: Request, user, kind: str, element_id: str) -> tuple[dict[str, Any], Integration | None, dict | None]:
    """An element of a page somebody may look at, its connection, and what keeps it from that if anything."""
    page = _home_page(db, page_id)
    board_for_viewer_id(db, page.board_id, user, kiosk_from_request(request, db))
    stored = page.home or {}
    layout = home_service.clean_layout(stored, stored.get("integration_id"))
    element = next((item for item in layout["elements"] if item["id"] == element_id and item["type"] == kind), None)
    if element is None:
        raise error("not_found", "There is no such element on this page.", status.HTTP_404_NOT_FOUND)
    integration = db.get(Integration, layout["integration_id"]) if layout["integration_id"] else None
    return element, integration, _connection_problem(integration)


def _find(offered: list[dict[str, Any]], element: dict[str, Any]) -> dict[str, Any] | None:
    """The lamp an element stands for: by its registry id, else by the entity id it was placed with."""
    for light in offered:
        if light["rid"] and light["rid"] == element["rid"]:
            return light
    return next((light for light in offered if light["entity_id"] == element["entity_id"]), None)


@router.get("/pages/{page_id}/home", summary="Read what stands on a home page")
async def read_home(page_id: int, request: Request, user: OptionalUser, db: DbSession) -> dict:
    """The arrangement, how its lamps stand, and what is wrong with the connection if anything.

    A connection that is gone, switched off or not answering is an answer, not
    an error: the page keeps what stands on it and says why its readings are
    missing. A lamp is found by its registry id first, so renaming it in Home
    Assistant does not take it off the page.
    """
    page = _home_page(db, page_id)
    board_for_viewer_id(db, page.board_id, user, kiosk_from_request(request, db))
    stored = page.home or {}
    layout = home_service.clean_layout(stored, stored.get("integration_id"))
    answer: dict = {"layout": layout, "version": page.layout_version or 0, "problem": None, "lights": {}, "climates": {}, "sensors": {}, "covers": {}, "actions": {}}
    integration = db.get(Integration, layout["integration_id"]) if layout["integration_id"] else None
    answer["problem"] = _connection_problem(integration)
    lamps = [element for element in layout["elements"] if element["type"] == "light"]
    heaters = [element for element in layout["elements"] if element["type"] == "climate"]
    watched = [element for element in layout["elements"] if element["type"] in home_control.SENSOR_KINDS]
    shutters = [element for element in layout["elements"] if element["type"] in home_control.COVER_KINDS]
    doings = [element for element in layout["elements"] if element["type"] in home_control.ACTION_KINDS]
    if answer["problem"] is not None or not (lamps or heaters or watched or shutters or doings) or integration is None:
        return answer
    try:
        offered = await _offered(integration) if lamps else []
        thermostats, sensors = await _thermostats(integration) if heaters else ([], [])
        answer["sensors"] = await _placed_sensors(integration, watched) if watched else {}
        answer["covers"] = _placed_covers(await _covers(integration), shutters) if shutters else {}
        answer["actions"] = _placed_actions(await _actions(integration, hass_switches.TRIGGERS + hass_switches.SWITCHES), doings) if doings else {}
    except AdapterError as failure:
        answer["problem"] = _problem(failure.code, failure.message, failure.hint)
        return answer
    for element in lamps:
        found = _find(offered, element)
        # Gone, hidden or disabled in Home Assistant since it was placed: the page says so.
        answer["lights"][element["id"]] = {**found, "missing": False} if found else {"missing": True}
    for element in heaters:
        answer["climates"][element["id"]] = _climate_of(element, thermostats, sensors)
    return answer


@router.get("/pages/{page_id}/home/lights", summary="The lamps a home page can offer")
async def offer_lights(page_id: int, user: CurrentUser, db: DbSession) -> dict:
    """Every lamp of the page's connection worth putting on a wall (``hass_registry.pick_lights``).

    For those who arrange the page only, and only on a connection they may
    build on: the list names every lamp in the house.
    """
    page = _home_page(db, page_id)
    require_board_id(db, page.board_id, user, "edit")
    stored = page.home or {}
    integration = db.get(Integration, stored["integration_id"]) if stored.get("integration_id") else None
    problem = _connection_problem(integration)
    if problem is not None or integration is None:
        return {"lights": [], "problem": problem}
    require_integration(db, integration.id, user)
    try:
        return {"lights": await _offered(integration), "problem": None}
    except AdapterError as failure:
        return {"lights": [], "problem": _problem(failure.code, failure.message, failure.hint)}


@router.get("/pages/{page_id}/home/climates", summary="The thermostats and temperature sensors a home page can offer")
async def offer_climates(page_id: int, user: CurrentUser, db: DbSession) -> dict:
    """Every thermostat of the page's connection, and the temperature sensors to read a room by.

    Like the lamps: for those who arrange the page, on a connection they may build on.
    """
    page = _home_page(db, page_id)
    require_board_id(db, page.board_id, user, "edit")
    stored = page.home or {}
    integration = db.get(Integration, stored["integration_id"]) if stored.get("integration_id") else None
    problem = _connection_problem(integration)
    if problem is not None or integration is None:
        return {"climates": [], "sensors": [], "problem": problem}
    require_integration(db, integration.id, user)
    try:
        thermostats, sensors = await _thermostats(integration)
    except AdapterError as failure:
        return {"climates": [], "sensors": [], "problem": _problem(failure.code, failure.message, failure.hint)}
    return {"climates": thermostats, "sensors": sensors, "problem": None}


@router.get("/pages/{page_id}/home/scenes", summary="The scenes and scripts a home page can offer")
async def offer_scenes(page_id: int, user: CurrentUser, db: DbSession) -> dict:
    """Every scene and script of the page's connection (``hass_switches.pick_actions``); for those who arrange the page."""
    integration, problem = _arranged(db, page_id, user)
    if problem is not None or integration is None:
        return {"scenes": [], "problem": problem}
    try:
        return {"scenes": await _actions(integration, hass_switches.TRIGGERS), "problem": None}
    except AdapterError as failure:
        return {"scenes": [], "problem": _problem(failure.code, failure.message, failure.hint)}


@router.get("/pages/{page_id}/home/switches", summary="The switches and helpers a home page can offer")
async def offer_switches(page_id: int, user: CurrentUser, db: DbSession) -> dict:
    """Every switch and ``input_boolean`` of the page's connection, with what its device draws; for those who arrange the page."""
    integration, problem = _arranged(db, page_id, user)
    if problem is not None or integration is None:
        return {"switches": [], "problem": problem}
    try:
        return {"switches": await _actions(integration, hass_switches.SWITCHES), "problem": None}
    except AdapterError as failure:
        return {"switches": [], "problem": _problem(failure.code, failure.message, failure.hint)}


@router.get("/pages/{page_id}/home/switches/{element_id}/energy", summary="What a switch's device used today")
async def switch_energy(page_id: int, element_id: str, request: Request, user: OptionalUser, db: DbSession,
                        member: str | None = Query(None, pattern=r"^(switch|input_boolean)\.[a-z0-9_]{1,200}$")) -> dict:
    """The energy the device of a switch used since midnight, from the statistics of its energy sensor; None where it has none."""
    element, integration, problem = _viewed(db, page_id, request, user, "switch", element_id) if member is None else _viewed(db, page_id, request, user, "switches", element_id)
    placed = [one for one in home_control.actions_of(element) if member is None or one["entity_id"] == member]
    if not placed:
        raise error("not_found", "There is no such one on this card.", status.HTTP_404_NOT_FOUND)
    if problem is not None or integration is None:
        return {"today": None, "problem": problem}
    _adapter, config, ctx = await collector.resolve_integration(integration.id)
    try:
        thing = _find(await _actions(integration, hass_switches.SWITCHES), placed[0])
        meter = (thing or {}).get("energy_entity")
        if not meter:
            return {"today": None, "problem": None}
        catalogue = await hass_stats.catalogue(config, ctx.cache, demo=collector.is_demo(integration))
        if hass_stats.kind_of(catalogue.get(meter)) != "sum":
            return {"today": None, "problem": None}
        wanted = {"rid": "", "entity_id": meter, "name": meter, "unit": "kWh", "kind": "sum", "source": "statistics", "current": None, "unavailable": False}
        answer = await hass_stats.series(config, ctx.cache, [wanted], "day", demo=collector.is_demo(integration))
    except AdapterError as failure:
        return {"today": None, "problem": _problem(failure.code, failure.message, failure.hint)}
    line = answer["series"][0]
    return {"today": None if line.get("missing") else line.get("total"), "problem": None}


@router.get("/pages/{page_id}/home/covers", summary="The covers a home page can offer")
async def offer_covers(page_id: int, user: CurrentUser, db: DbSession) -> dict:
    """Every shutter, blind and awning of the page's connection (``hass_covers.pick_covers``); for those who arrange the page."""
    integration, problem = _arranged(db, page_id, user)
    if problem is not None or integration is None:
        return {"covers": [], "problem": problem}
    try:
        return {"covers": await _covers(integration), "problem": None}
    except AdapterError as failure:
        return {"covers": [], "problem": _problem(failure.code, failure.message, failure.hint)}


@router.get("/pages/{page_id}/home/contacts", summary="The doors and windows a home page can show")
async def offer_contacts(page_id: int, user: CurrentUser, db: DbSession) -> dict:
    """Every door, window and opening of the page's connection (``hass_sensors.pick_contacts``); for those who arrange the page."""
    integration, problem = _arranged(db, page_id, user)
    if problem is not None or integration is None:
        return {"contacts": [], "problem": problem}
    try:
        contacts, _readings = await _house_sensors(integration)
    except AdapterError as failure:
        return {"contacts": [], "problem": _problem(failure.code, failure.message, failure.hint)}
    return {"contacts": contacts, "problem": None}


@router.get("/pages/{page_id}/home/readings", summary="The temperature and humidity sensors a home page can show")
async def offer_readings(page_id: int, user: CurrentUser, db: DbSession) -> dict:
    """Every temperature and humidity sensor of the page's connection, each with its device to pair them by."""
    integration, problem = _arranged(db, page_id, user)
    if problem is not None or integration is None:
        return {"readings": [], "problem": problem}
    try:
        _contacts, readings = await _house_sensors(integration)
    except AdapterError as failure:
        return {"readings": [], "problem": _problem(failure.code, failure.message, failure.hint)}
    return {"readings": readings, "problem": None}


def _arranged(db: DbSession, page_id: int, user) -> tuple[Integration | None, dict | None]:
    """The connection of a page somebody arranges and may build on, or what keeps them from it."""
    page = _home_page(db, page_id)
    require_board_id(db, page.board_id, user, "edit")
    stored = page.home or {}
    integration = db.get(Integration, stored["integration_id"]) if stored.get("integration_id") else None
    problem = _connection_problem(integration)
    if problem is None and integration is not None:
        require_integration(db, integration.id, user)
    return integration, problem


@router.get("/pages/{page_id}/home/sensors", summary="The sensors a statistics card on a home page can show")
async def offer_sensors(page_id: int, user: CurrentUser, db: DbSession) -> dict:
    """Every sensor of the page's connection with statistics or a number (``hass_stats.pick_sensors``); for those who arrange the page."""
    page = _home_page(db, page_id)
    require_board_id(db, page.board_id, user, "edit")
    stored = page.home or {}
    integration = db.get(Integration, stored["integration_id"]) if stored.get("integration_id") else None
    problem = _connection_problem(integration)
    if problem is not None or integration is None:
        return {"sensors": [], "problem": problem}
    require_integration(db, integration.id, user)
    try:
        return {"sensors": await _sensors(integration), "problem": None}
    except AdapterError as failure:
        return {"sensors": [], "problem": _problem(failure.code, failure.message, failure.hint)}


@router.get("/pages/{page_id}/home/stats/{element_id}", summary="What a statistics card on a home page shows")
async def read_stats(page_id: int, element_id: str, request: Request, user: OptionalUser, db: DbSession,
                     period: str = Query("24h", pattern=r"^(24h|7d|30d|1y|day|week)$")) -> dict:
    """The points of the card's sensors over one period, from Home Assistant's statistics or history.

    For everyone who may look at the page, a display too, and only for the
    sensors the card names: nobody asks for another sensor through it. A
    connection that is gone or not answering is an answer, as on the page.
    """
    element, integration, problem = _viewed(db, page_id, request, user, "stat", element_id)
    empty: dict[str, Any] = {"period": period, "series": [], "problem": problem}
    if (period in hass_stats.COMPARE) != (element["style"] == "compare"):
        raise error("bad_period", "This card does not show that period.", status.HTTP_422_UNPROCESSABLE_CONTENT)
    if problem is not None or integration is None:
        return empty
    _adapter, config, ctx = await collector.resolve_integration(integration.id)
    try:
        offered = await _sensors(integration)
        wanted = [_find(offered, sensor) for sensor in element["sensors"]]
        answer = await hass_stats.series(config, ctx.cache, wanted, period, demo=collector.is_demo(integration))
    except AdapterError as failure:
        return {**empty, "problem": _problem(failure.code, failure.message, failure.hint)}
    return {**answer, "problem": None}


@router.get("/pages/{page_id}/home/climates/{element_id}/history", summary="What a thermostat on a home page did")
async def read_climate_history(page_id: int, element_id: str, request: Request, user: OptionalUser, db: DbSession,
                               period: str = Query("24h", pattern=r"^(24h|7d)$")) -> dict:
    """Room, target and heating times over 24 hours or a week, read by the sensor the page names for it."""
    element, integration, problem = _viewed(db, page_id, request, user, "climate", element_id)
    if problem is not None or integration is None:
        return {"period": period, "problem": problem}
    _adapter, config, ctx = await collector.resolve_integration(integration.id)
    try:
        thermostats, _temperatures = await _thermostats(integration)
        thermostat = _find(thermostats, element)
        if thermostat is None:
            return {"period": period, "problem": _problem("climate_missing", "This thermostat is no longer in Home Assistant, or it is hidden there.")}
        wanted = element.get("sensor")
        sensor = _find(await _sensors(integration), wanted) if wanted else None
        answer = await hass_stats.climate_history(config, ctx.cache, thermostat, sensor, period, demo=collector.is_demo(integration))
    except AdapterError as failure:
        return {"period": period, "problem": _problem(failure.code, failure.message, failure.hint)}
    return {**answer, "problem": None}


@router.put("/pages/{page_id}/home", summary="Save what stands where on a home page")
def save_home(page_id: int, body: HomeLayoutBody, user: CurrentUser, db: DbSession) -> dict:
    """Refused when it started from an older version, like the card layouts (``put_layouts``)."""
    page = _home_page(db, page_id)
    board, _ = require_board_id(db, page.board_id, user, "edit")
    if body.version is not None and body.version != (page.layout_version or 0):
        raise error(
            "layout_moved_on",
            "Somebody else changed this page while you were arranging it. Reload to see their version.",
            status.HTTP_409_CONFLICT,
        )
    stored = page.home or {}
    # The connection stays the one the page was made with, whatever the browser sends.
    layout = home_service.clean_layout({"elements": body.elements}, stored.get("integration_id"))
    page.home = layout
    page.layout_version = (page.layout_version or 0) + 1
    db.commit()
    home_live.forget(stored.get("integration_id"))
    hub.publish(board_topic(board.id), "board", {"id": board.id, "changed": True})
    logger.info("Home page %r of board %r arranged by %s: %d element(s).", page.name, board.slug, user.username, len(layout["elements"]))
    return {"layout": layout, "version": page.layout_version}
