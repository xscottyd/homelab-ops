"""AdGuard Home is read-only: its cards render, protection cannot be changed.

The summary and top widgets still come from the two GET endpoints the adapter
uses. No card offers enable/disable, the adapter's own ``action`` hook fails
closed, and a crafted widget-action POST is refused before any request reaches
``/control/protection``.
"""

from __future__ import annotations

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.adapters import get_adapter
from app.adapters.adguard import AdguardAdapter
from app.adapters.base import AdapterError, Context

from .conftest import CSRF, setup_admin

ADGUARD = "http://dns.example.com"
CONFIG = {"url": ADGUARD, "username": "admin", "password": "x"}


@pytest.fixture
def ctx() -> Context:
    return Context(httpx.AsyncClient(), integration_id=1, widget_id=1, cache={})


def _answers(*, protection_enabled: bool = True, **stats: object) -> None:
    respx.get(f"{ADGUARD}/control/stats").mock(return_value=httpx.Response(200, json={
        "num_dns_queries": 20_000, "num_blocked_filtering": 3_400, "avg_processing_time": 0.021,
        "top_blocked_domains": [{"ads.example.com": 812}, {"track.example.com": 405}],
        **stats,
    }))
    respx.get(f"{ADGUARD}/control/status").mock(return_value=httpx.Response(200, json={
        "version": "v0.107.60", "protection_enabled": protection_enabled,
    }))


@respx.mock
async def test_summary_still_renders_from_control_get_and_offers_no_action(ctx: Context) -> None:
    _answers()
    data = await get_adapter("adguard").fetch("summary", CONFIG, {}, ctx)
    assert data.status == "ok"
    assert data.primary == {"label": "Blocked", "value": 17.0, "unit": "%"}
    assert data.metrics == {"blocked_percent": 17.0, "queries": 20_000.0}
    assert data.secondary == [
        {"label": "Queries", "value": 20_000},
        {"label": "Blocked", "value": 3_400},
        {"label": "Avg", "value": 21, "unit": "ms"},
    ]
    assert data.actions == []
    assert all("actions" not in item for item in data.items)


@respx.mock
async def test_paused_protection_warns_and_offers_no_resume_action(ctx: Context) -> None:
    _answers(protection_enabled=False)
    data = await get_adapter("adguard").fetch("summary", CONFIG, {}, ctx)
    assert data.status == "warn"
    assert data.primary["label"] == "Protection paused"
    assert data.actions == []


@respx.mock
async def test_top_widget_still_renders_from_stats_and_offers_no_action(ctx: Context) -> None:
    _answers()
    data = await get_adapter("adguard").fetch("top", CONFIG, {"limit": 1}, ctx)
    assert [(item["title"], item["value"]) for item in data.items] == [("ads.example.com", 812)]
    assert data.actions == []
    assert all("actions" not in item for item in data.items)


def test_demo_summary_and_top_emit_no_actions() -> None:
    adapter = get_adapter("adguard")
    summary = adapter.demo("summary", {}, 0)
    assert summary.primary["label"] == "Blocked" and summary.secondary
    assert summary.actions == []
    top = adapter.demo("top", {"limit": 4}, 0)
    assert top.items and top.actions == []
    assert all("actions" not in item for item in top.items)


@pytest.mark.parametrize("action_id", ["enable", "disable"])
async def test_action_entry_point_fails_closed_without_a_request(ctx: Context, action_id: str) -> None:
    adapter = AdguardAdapter()
    with respx.mock(assert_all_called=False) as router:
        protection = router.post(f"{ADGUARD}/control/protection")
        with pytest.raises(AdapterError) as caught:
            await adapter.action("summary", action_id, {"duration": 300_000}, CONFIG, {}, ctx)
    assert caught.value.code == "read_only"
    assert not protection.called
    assert len(router.calls) == 0


@respx.mock
def test_a_crafted_protection_action_is_refused_without_touching_control(client: TestClient) -> None:
    setup_admin(client)
    integration = client.post(
        "/api/v1/integrations",
        json={"kind": "adguard", "name": "DNS", "config": CONFIG},
        headers=CSRF,
    )
    assert integration.status_code == 201, integration.text
    board = client.post("/api/v1/boards", json={"name": "Wall"}, headers=CSRF)
    assert board.status_code == 201, board.text
    widget = client.post(
        f"/api/v1/pages/{board.json()['pages'][0]['id']}/widgets",
        json={"kind": "adguard.summary", "integration_id": integration.json()["id"]},
        headers=CSRF,
    )
    assert widget.status_code == 201, widget.text
    widget_id = widget.json()["widget"]["id"]

    _answers()
    protection = respx.post(f"{ADGUARD}/control/protection").mock(return_value=httpx.Response(200, json={}))
    refreshed = client.post(f"/api/v1/widgets/{widget_id}/refresh", headers=CSRF)
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["actions"] == []

    answer = client.post(
        f"/api/v1/widgets/{widget_id}/actions/disable",
        json={"params": {"duration": 300_000}},
        headers=CSRF,
    )
    assert answer.status_code == 400, answer.text
    assert answer.json()["detail"]["code"] == "no_such_action"
    assert not protection.called
