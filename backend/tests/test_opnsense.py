"""OPNsense is strictly read-only.

B4: the adapter only reads through ``_get`` -> ``ctx.get_json`` (GET), inherits
the base ``action`` refusal, and exposes no firewall mutation path through
either the adapter or the generic widget action route. The generic action
route itself must stay in place for adapters that do offer actions.
"""

from __future__ import annotations

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.adapters.base import Adapter, AdapterError, Context
from app.adapters.opnsense import OpnsenseAdapter

from .conftest import CSRF, setup_admin

OPNSENSE = "https://opnsense.example.com"
CONFIG = {"url": OPNSENSE, "api_key": "k", "api_secret": "s", "insecure": False}

REFUSED_ACTIONS = ("reconfigure", "setconfig", "firewall.deleteState", "POST", "arbitrary.action")


def _mock_reads(router: respx.MockRouter) -> None:
    router.get(f"{OPNSENSE}/api/diagnostics/system/systemResources").mock(
        return_value=httpx.Response(
            200,
            json={
                "memory": {"used": 2_000_000_000, "total": 8_000_000_000},
                "loadavg": [0.42, 0.31, 0.28],
                "uptime": 1_140_000,
            },
        )
    )
    router.get(f"{OPNSENSE}/api/core/firmware/status").mock(
        return_value=httpx.Response(200, json={"updates": 3, "product_version": "26.1"})
    )
    router.get(f"{OPNSENSE}/api/routes/gateway/status").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {
                        "name": "WAN_DHCP",
                        "address": "203.0.113.1",
                        "status": "none",
                        "status_translated": "Online",
                        "delay": "12.4 ms",
                        "loss": "0 %",
                    },
                ],
            },
        )
    )


@pytest.fixture
def ctx() -> Context:
    return Context(httpx.AsyncClient(), integration_id=1, widget_id=1, cache={})


# -- 1. the adapter refuses every action without touching the network --------


@pytest.mark.parametrize("action_id", REFUSED_ACTIONS)
async def test_adapter_action_is_refused_without_any_http_call(ctx: Context, action_id: str) -> None:
    adapter = OpnsenseAdapter()
    params = {"path": "/api/core/firmware/update", "payload": {"action": action_id}}
    with respx.mock(assert_all_called=False) as router:
        with pytest.raises(AdapterError) as caught:
            await adapter.action("system", action_id, params, CONFIG, {}, ctx)
    assert caught.value.code == "no_such_action"
    assert len(router.calls) == 0


async def test_adapter_inherits_the_base_action_refusal() -> None:
    assert OpnsenseAdapter.action is Adapter.action


# -- 2. the API refuses crafted actions without a non-GET request -------------


def test_crafted_widget_actions_are_refused_without_an_opnsense_mutation(client: TestClient) -> None:
    setup_admin(client)
    integration = client.post(
        "/api/v1/integrations",
        json={"kind": "opnsense", "name": "Firewall", "config": CONFIG},
        headers=CSRF,
    )
    assert integration.status_code == 201, integration.text
    board = client.post("/api/v1/boards", json={"name": "Wall"}, headers=CSRF)
    assert board.status_code == 201, board.text
    widget = client.post(
        f"/api/v1/pages/{board.json()['pages'][0]['id']}/widgets",
        json={"kind": "opnsense.system", "integration_id": integration.json()["id"]},
        headers=CSRF,
    )
    assert widget.status_code == 201, widget.text
    widget_id = widget.json()["widget"]["id"]

    with respx.mock(assert_all_called=False) as router:
        _mock_reads(router)
        refreshed = client.post(f"/api/v1/widgets/{widget_id}/refresh", headers=CSRF)
        assert refreshed.status_code == 200, refreshed.text
        data = refreshed.json()
        assert data.get("actions", []) == []
        assert all("actions" not in item for item in data.get("items") or [])

        calls_after_refresh = len(router.calls)
        assert calls_after_refresh >= 2, "the refresh never reached the mocked OPNsense reads"
        assert all(call.request.method == "GET" for call in router.calls)

        for action_id in REFUSED_ACTIONS:
            answer = client.post(
                f"/api/v1/widgets/{widget_id}/actions/{action_id}",
                json={"params": {"path": "/api/core/firmware/update"}},
                headers=CSRF,
            )
            assert answer.status_code == 400, f"{action_id}: {answer.text}"
            assert answer.json()["detail"]["code"] == "no_such_action"

        assert len(router.calls) == calls_after_refresh, "a refused action made a remote request"
        assert all(call.request.method == "GET" for call in router.calls)
        mutating = [
            call.request.method
            for call in router.calls
            if call.request.method in {"POST", "PUT", "DELETE", "PATCH"}
        ]
        assert mutating == []


# -- 3. every request the adapter makes is a GET ------------------------------


class RecordingContext(Context):
    def __init__(self, client: httpx.AsyncClient) -> None:
        super().__init__(client, integration_id=1, widget_id=1, cache={})
        self.calls: list[tuple[str, str]] = []

    async def request(self, method: str, url: str, **kwargs):  # type: ignore[no-untyped-def]
        self.calls.append((method, url))
        return await super().request(method, url, **kwargs)


async def test_adapter_has_no_post_style_helper() -> None:
    adapter = OpnsenseAdapter()
    for name in ("post", "_post", "put", "_put", "delete", "_delete", "patch", "_patch", "request", "_request"):
        assert name not in OpnsenseAdapter.__dict__, f"OPNsense adapter grew a {name} helper"
    assert not hasattr(adapter, "post")
    assert not hasattr(adapter, "_post")
    assert not hasattr(adapter, "request")


async def test_fetch_and_test_only_issue_get_requests() -> None:
    adapter = OpnsenseAdapter()
    recorder = RecordingContext(httpx.AsyncClient())
    with respx.mock(assert_all_called=False) as router:
        _mock_reads(router)
        message = await adapter.test(CONFIG, recorder)
        assert message == "OPNsense 26.1 answers."
        system = await adapter.fetch("system", CONFIG, {}, recorder)
        gateways = await adapter.fetch("gateways", CONFIG, {}, recorder)

        assert system.actions == []
        assert all("actions" not in item for item in system.items)
        assert gateways.actions == []
        assert all("actions" not in item for item in gateways.items)

        assert len(router.calls) >= 4, "expected the firmware, resources and gateway reads"
        assert all(call.request.method == "GET" for call in router.calls)
        assert recorder.calls, "the recording context saw no request at all"
        assert all(method == "GET" for method, _ in recorder.calls)


# -- 4. OpenAPI exposes no OPNsense mutation routes ----------------------------


def test_openapi_exposes_no_opnsense_mutation_routes() -> None:
    from app.main import app

    paths = app.openapi()["paths"]
    offending = {
        path: sorted(methods - {"get"})
        for path, methods in paths.items()
        if "opnsense" in path.lower() and methods - {"get"}
    }
    assert offending == {}, f"OPNsense mutation routes are exposed: {offending}"


def test_generic_widget_action_route_is_still_present() -> None:
    from app.main import app

    paths = app.openapi()["paths"]
    route = "/api/v1/widgets/{widget_id}/actions/{action_id}"
    assert route in paths, "the generic widget action route other adapters need is gone"
    assert "post" in paths[route]
