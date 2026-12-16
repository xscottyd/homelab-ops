"""Tiles: a list's rows drawn as a grid of small tiles, opted in per widget."""

from __future__ import annotations

from app.adapters import all_adapters, get_adapter
from app.adapters.base import RENDERER_MIN, WidgetData, WidgetType, as_tiles, shape_for_display


def _views(widget: WidgetType) -> list[tuple[str, str]]:
    field = next((one for one in widget.options if one.name == "view"), None)
    return list(field.options) if field else []


def test_tiles_have_a_floor_of_their_own() -> None:
    assert RENDERER_MIN["tiles"] == (2, 2)


def test_tiles_are_offered_only_where_declared() -> None:
    offered = {
        f"{adapter.kind}.{widget.kind}"
        for adapter in all_adapters()
        for widget in adapter.widgets
        if "tiles" in {value for value, _ in _views(widget)}
    }
    declared = {
        f"{adapter.kind}.{widget.kind}"
        for adapter in all_adapters()
        for widget in adapter.widgets
        if widget.renderer == "list" and widget.tiles
    }
    assert offered == declared
    assert {"homeassistant.entities", "unraid.docker", "unraid.vms"} <= declared


def test_the_tiles_view_keeps_the_rows_it_draws() -> None:
    rows = WidgetData(items=[{"title": "Kitchen", "value": "on", "status": "ok"}])
    shaped = as_tiles(rows, {"view": "tiles"})
    assert shaped.meta["renderer"] == "tiles"
    assert shaped.items == [{"title": "Kitchen", "value": "on", "status": "ok"}]
    assert as_tiles(WidgetData(items=[]), {"view": "value"}).meta.get("renderer") is None


def test_only_list_widgets_offer_tiles() -> None:
    widget = WidgetType(kind="x", label="X", description="", renderer="value", tiles=True)
    assert "tiles" not in {value for value, _ in _views(widget)}


def test_homeassistant_entities_offers_tiles_and_keeps_its_rows() -> None:
    adapter = get_adapter("homeassistant")
    widget = adapter.widget("entities")
    assert ("tiles", "Tiles") in _views(widget)

    raw = adapter.demo("entities", {}, tick=0)
    expected = [dict(item) for item in raw.items]
    shaped = shape_for_display(raw, adapter, "entities", {"view": "tiles"})
    assert shaped.meta["renderer"] == "tiles"
    assert shaped.items == expected
    assert [item["title"] for item in shaped.items][:2] == ["Kitchen", "Garden pump"]


def test_unraid_containers_and_vms_offer_tiles_and_keep_their_rows() -> None:
    adapter = get_adapter("unraid")
    for kind, first in (("docker", "example-running"), ("vms", "Example VM")):
        assert ("tiles", "Tiles") in _views(adapter.widget(kind)), kind
        raw = adapter.demo(kind, {}, tick=0)
        expected = [dict(item) for item in raw.items]
        shaped = shape_for_display(raw, adapter, kind, {"view": "tiles"})
        assert shaped.meta["renderer"] == "tiles", kind
        assert shaped.items == expected, kind
        assert shaped.items[0]["title"] == first, kind


def test_unraid_system_already_offers_its_number_drawings() -> None:
    views = {value for value, _ in _views(get_adapter("unraid").widget("system"))}
    assert {"gauge", "meter", "segments", "chart"} <= views
