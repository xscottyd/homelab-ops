"""Proxmox VE read-only storage telemetry: datastores, usage, flags and gaps."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from app.adapters import get_adapter
from app.adapters.base import AdapterError, Context
from app.adapters.proxmox import MAX_CONTENT_NAMES, MAX_DATASTORES

URL = "https://pve.example.com:8006"
CONFIG = {"url": URL, "token_id": "nexdeck@pve!dashboard", "token_secret": "synthetic-secret"}
FIXTURES = Path(__file__).parent / "fixtures" / "proxmox"


def load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def ctx() -> Context:
    return Context(httpx.AsyncClient(), integration_id=1, widget_id=1, cache={})


def serve(nodes_body: dict[str, Any], storage_body: dict[str, Any], *, storage_status: int = 200) -> list[tuple[str, str]]:
    asked: list[tuple[str, str]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append((request.url.path, request.url.params.get("type", "")))
        assert request.headers.get("Authorization") == "PVEAPIToken=nexdeck@pve!dashboard=synthetic-secret"
        if request.url.path == "/api2/json/nodes":
            return httpx.Response(200, json=nodes_body)
        if request.url.path == "/api2/json/cluster/resources" and request.url.params.get("type") == "storage":
            return httpx.Response(storage_status, json=storage_body)
        return httpx.Response(404, json={"data": None})

    respx.get(url__regex=rf"{re.escape(URL)}/api2/json/.*").mock(side_effect=answer)
    return asked


def item_map(data: Any) -> dict[str, dict[str, Any]]:
    return {item["title"]: item for item in data.items}


def test_storage_widget_is_declared_metric_free_and_read_only() -> None:
    widget = next(one for one in get_adapter("proxmox").widgets if one.kind == "storage")
    assert widget.renderer == "list"
    assert widget.metrics == ()
    assert widget.refresh_seconds == 60
    assert widget.default_size == (4, 4)
    assert widget.label == "Node storage"


@respx.mock
async def test_normal_multi_node_datastores_show_type_content_usage_and_flags() -> None:
    asked = serve(load("nodes.json"), load("storage_normal.json"))
    data = await get_adapter("proxmox").fetch("storage", CONFIG, {}, ctx())
    assert {path for path, _ in asked} == {"/api2/json/nodes", "/api2/json/cluster/resources"}
    assert ("/api2/json/cluster/resources", "storage") in asked

    items = item_map(data)
    assert list(items) == ["local", "local-lvm", "nas-backups"]
    assert data.meta == {"total": 3, "shown": 3, "truncated": False}
    assert data.status == "ok"
    assert data.metrics == {}
    assert all("actions" not in item for item in data.items)

    local = items["local"]
    assert "pve-a, pve-b" in local["subtitle"]
    assert "dir" in local["subtitle"]
    assert "iso, vztmpl, backup" in local["subtitle"]
    assert "30.0 GB / 200.0 GB" in local["subtitle"]
    assert "170.0 GB free" in local["subtitle"]
    assert "not shared" in local["subtitle"]
    assert local["value"] == "15.0 %" and local["progress"] == 15.0

    lvm = items["local-lvm"]
    assert "lvmthin" in lvm["subtitle"]
    assert lvm["value"] == "25.0 %" and lvm["progress"] == 25.0

    backups = items["nas-backups"]
    assert "pve-a, pve-b" in backups["subtitle"]
    assert "nfs" in backups["subtitle"]
    assert "shared" in backups["subtitle"]
    assert backups["value"] == "50.0 %" and backups["progress"] == 50.0
    assert "2.0 TB / 4.0 TB" in backups["subtitle"], "a shared store reported per node is counted once"


@respx.mock
async def test_zero_used_with_a_real_total_is_a_true_zero() -> None:
    serve(load("nodes.json"), load("storage_edge_cases.json"))
    items = item_map(await get_adapter("proxmox").fetch("storage", CONFIG, {}, ctx()))
    empty = items["empty-store"]
    assert empty["status"] == "ok"
    assert empty["value"] == "0.0 %"
    assert empty["progress"] == 0.0
    assert "0 B / 100.0 GB" in empty["subtitle"]
    assert "100.0 GB free" in empty["subtitle"]
    assert "?" not in empty["subtitle"]


@respx.mock
async def test_null_used_is_unknown_not_zero() -> None:
    serve(load("nodes.json"), load("storage_edge_cases.json"))
    items = item_map(await get_adapter("proxmox").fetch("storage", CONFIG, {}, ctx()))
    unknown = items["unknown-store"]
    assert unknown["status"] == "unknown"
    assert unknown["value"] == "?"
    assert "progress" not in unknown
    assert "? / 500.0 GB" in unknown["subtitle"]
    assert "0 B" not in unknown["subtitle"]


@respx.mock
async def test_offline_storage_and_storage_on_an_offline_node_are_bad() -> None:
    serve(load("nodes_offline.json"), load("storage_edge_cases.json"))
    data = await get_adapter("proxmox").fetch("storage", CONFIG, {}, ctx())
    items = item_map(data)

    offline = items["offline-store"]
    assert offline["status"] == "bad"
    assert "offline" in offline["subtitle"]

    node_down = items["node-down-store"]
    assert node_down["status"] == "bad"
    assert "pve-b" in node_down["subtitle"] and "offline" in node_down["subtitle"]
    assert data.status == "bad"


@respx.mock
async def test_disabled_storage_is_marked_disabled() -> None:
    serve(load("nodes.json"), load("storage_edge_cases.json"))
    items = item_map(await get_adapter("proxmox").fetch("storage", CONFIG, {}, ctx()))
    disabled = items["disabled-store"]
    assert disabled["status"] == "warn"
    assert "disabled" in disabled["subtitle"]
    assert "active" in disabled["subtitle"]
    assert disabled["value"] == "10.0 %"


@respx.mock
async def test_long_datastore_and_content_lists_are_bounded() -> None:
    long_content = "images,rootdir,iso,vztmpl,backup,snippets,metrics,other"
    entries = [
        {
            "type": "storage", "storage": f"store-{index:02d}", "node": "pve-a", "plugintype": "dir",
            "content": long_content if index == 0 else "images", "status": "available",
            "active": 1, "enabled": 1, "shared": 0, "used": 10 * 1024 ** 3, "maxdisk": 100 * 1024 ** 3,
        }
        for index in range(60)
    ]
    serve(load("nodes.json"), {"data": entries})
    data = await get_adapter("proxmox").fetch("storage", CONFIG, {}, ctx())
    assert len(data.items) == MAX_DATASTORES == 50
    assert data.meta == {"total": 60, "shown": 50, "truncated": True}
    first = data.items[0]
    assert first["title"] == "store-00"
    shown = ["images", "rootdir", "iso", "vztmpl", "backup"][:MAX_CONTENT_NAMES]
    assert f"{', '.join(shown)} (+3)" in first["subtitle"]
    assert "other" not in first["subtitle"]
    assert "store-59" not in {item["title"] for item in data.items}


@respx.mock
async def test_empty_datastore_list_with_a_node_present_is_an_honest_empty_list() -> None:
    serve(load("nodes.json"), {"data": []})
    data = await get_adapter("proxmox").fetch("storage", CONFIG, {}, ctx())
    assert data.items == []
    assert data.status == "ok"
    assert data.meta == {"total": 0, "shown": 0, "truncated": False}


@respx.mock
async def test_no_nodes_at_all_keeps_the_no_nodes_diagnostic() -> None:
    asked = serve({"data": []}, {"data": []})
    with pytest.raises(AdapterError) as failed:
        await get_adapter("proxmox").fetch("storage", CONFIG, {}, ctx())
    assert failed.value.code == "no_nodes"
    assert "/api2/json/cluster/resources" not in {path for path, _ in asked}


@respx.mock
async def test_storage_permission_refusal_is_an_error_not_an_empty_healthy_list() -> None:
    serve(load("nodes.json"), {"data": []}, storage_status=403)
    with pytest.raises(AdapterError) as failed:
        await get_adapter("proxmox").fetch("storage", CONFIG, {}, ctx())
    assert failed.value.code == "auth_failed"


def test_demo_storage_rows_are_synthetic_metric_free_and_shared_once() -> None:
    data = get_adapter("proxmox").demo("storage", {}, 0)
    assert [item["title"] for item in data.items] == ["local", "local-lvm", "nas-backups"]
    assert data.metrics == {}
    assert all("actions" not in item for item in data.items)
    assert all(item["value"].endswith(" %") and isinstance(item["progress"], float) for item in data.items)
    backups = item_map(data)["nas-backups"]
    assert "pve-a, pve-b" in backups["subtitle"] and "shared" in backups["subtitle"]
    assert "? " not in backups["value"]
