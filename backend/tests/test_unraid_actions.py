"""Unraid controls (U15): allowlisted mutations, target binding and central policy."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.adapters.base import AdapterError, Context, WidgetData
from app.adapters.unraid import (
    CONTROL_MUTATIONS,
    UNRAID_CONTROL_ACTIONS,
    UnraidAdapter,
    plain_target,
)
from app.db import db_session
from app.models import ActionJob
from app.services import action_security
from app.services import collector as collector_module
from app.services.collector import collector
from app.services.state import live

from .conftest import ADMIN, CSRF, create_user, login, setup_admin

URL = "https://tower.example.com"
CONFIG = {"url": URL, "api_key": "key"}
FIXTURES = Path(__file__).parent / "fixtures" / "unraid"
class _FreshSession:
    """A session whose step-up is fresh *now*, however long the suite has run."""
    kind = "password"
    revoked = False

    @property
    def step_up_at(self) -> datetime:
        return datetime.now(UTC)


FRESH = _FreshSession()

#: The exact fixed mutation and fixture key for each allowed control. The
#: target travels only as ``$id``, never in the query text.
ALLOWED = {
    ("docker", "start"): (
        "mutation ($id: String!) { docker { start(id: $id) } }",
        "docker_start",
    ),
    ("docker", "stop"): (
        "mutation ($id: String!) { docker { stop(id: $id) } }",
        "docker_stop",
    ),
    ("docker", "restart"): (
        "mutation ($id: String!) { docker { restart(id: $id) } }",
        "docker_restart",
    ),
    ("docker", "update"): (
        "mutation ($id: String!) { docker { updateContainer(id: $id) } }",
        "docker_update",
    ),
    ("vms", "start"): (
        "mutation ($id: String!) { vm { start(id: $id) } }",
        "vm_start",
    ),
    ("vms", "stop"): (
        "mutation ($id: String!) { vm { stop(id: $id) } }",
        "vm_stop",
    ),
    ("vms", "reboot"): (
        "mutation ($id: String!) { vm { reboot(id: $id) } }",
        "vm_reboot",
    ),
}


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def ctx() -> Context:
    return Context(httpx.AsyncClient(), integration_id=1, widget_id=1, cache={})


def _board(client: TestClient, name: str = "Wall") -> dict:
    answer = client.post("/api/v1/boards", json={"name": name}, headers=CSRF)
    assert answer.status_code == 201, answer.text
    return answer.json()


def _unraid_card(client: TestClient, *, widget_kind: str = "docker", demo: bool = False) -> tuple[dict, dict, dict]:
    integration = client.post(
        "/api/v1/integrations",
        json={
            "kind": "unraid",
            "name": "Tower",
            "config": {} if demo else {"url": URL, "api_key": "key"},
            "demo": demo,
        },
        headers=CSRF,
    )
    assert integration.status_code in (200, 201), integration.text
    board = _board(client)
    widget = client.post(
        f"/api/v1/pages/{board['pages'][0]['id']}/widgets",
        json={"kind": f"unraid.{widget_kind}", "integration_id": integration.json()["id"]},
        headers=CSRF,
    )
    assert widget.status_code == 201, widget.text
    return integration.json(), board, widget.json()["widget"]


def _offer_live(widget_id: int, action_id: str = "start", params: dict | None = None,
                widget_kind: str = "docker") -> dict:
    params = dict(params if params is not None else {"id": "example-running"})
    live.set(widget_id, WidgetData(items=[{
        "id": params.get("id", "example-running"),
        "title": params.get("id") or "example-running",
        "state": "RUNNING" if widget_kind == "docker" else "SHUTDOWN",
        "actions": [{"id": action_id, "label": action_id.title(), "params": params}],
    }]))
    return params


def _step_up(client: TestClient, password: str = ADMIN["password"]) -> None:
    answer = client.post("/api/v1/auth/step-up", json={"password": password}, headers=CSRF)
    assert answer.status_code == 200, answer.text


def _post_action(client: TestClient, widget_id: int, action_id: str, params: dict, *,
                 key: str | None = "unraid-key", headers: dict | None = None):
    merged = {**CSRF, **(headers or {})}
    if key is not None:
        merged[action_security.IDEMPOTENCY_HEADER] = key
    return client.post(
        f"/api/v1/widgets/{widget_id}/actions/{action_id}",
        json={"params": params},
        headers=merged,
    )


@pytest.fixture
def quiet_collector(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(collector, "running", False)
    monkeypatch.setattr(collector_module, "spawn", lambda *args, **kwargs: None)


# ---------------------------------------------------------------------------
# Adapter: allowed mutations, exact queries and variables
# ---------------------------------------------------------------------------


@respx.mock
@pytest.mark.parametrize(("widget_kind", "action_id"), sorted(ALLOWED))
async def test_allowed_action_sends_one_fixed_mutation_with_the_target_as_a_variable(
    ctx: Context, widget_kind: str, action_id: str,
) -> None:
    query, fixture_key = ALLOWED[(widget_kind, action_id)]
    payload = load_fixture("action_responses.json")[fixture_key]
    target = "example-running" if widget_kind == "docker" else "9f1c2a10-0000-4000-8000-000000000001"
    route = respx.post(f"{URL}/graphql").mock(return_value=httpx.Response(200, json=payload))

    message = await UnraidAdapter().action(widget_kind, action_id, {"id": target}, CONFIG, {}, ctx)

    assert isinstance(message, str) and message and "sent" in message.lower()
    assert len(route.calls) == 1
    request = route.calls[0].request
    assert request.method == "POST" and request.url.path == "/graphql"
    assert request.headers["x-api-key"] == "key"
    body = json.loads(request.content)
    assert body["query"] == query
    assert body["variables"] == {"id": target}
    assert target not in body["query"]
    assert "$id" in body["query"]


@respx.mock
@pytest.mark.parametrize(
    "widget_kind,action_id",
    [
        ("docker", "removeContainer"),
        ("docker", "forceStop"),
        ("docker", "reset"),
        ("docker", "updateAllContainers"),
        ("docker", "parity"),
        ("docker", "array.stop"),
        ("docker", "startContainer"),
        ("vms", "reset"),
        ("vms", "forceStop"),
        ("vms", "removeContainer"),
        ("vms", "remove"),
        ("docker", "start/../stop"),
        ("docker", "../start"),
        ("guests", "start"),
        ("system", "start"),
        ("array", "stop"),
    ],
)
async def test_excluded_and_arbitrary_actions_are_refused_without_http(
    ctx: Context, widget_kind: str, action_id: str,
) -> None:
    route = respx.post(f"{URL}/graphql").mock(return_value=httpx.Response(200, json={"data": {}}))
    with pytest.raises(AdapterError) as refused:
        await UnraidAdapter().action(widget_kind, action_id, {"id": "example-running"}, CONFIG, {}, ctx)
    assert refused.value.code == "no_such_action"
    assert len(route.calls) == 0


@respx.mock
@pytest.mark.parametrize(
    "target",
    [
        "../example",
        "a/b",
        "a\\b",
        "a?b",
        "a:b",
        "{id}",
        '"id"',
        "'id'",
        "line\nbreak",
        "has space",
        "..",
        "x" * 129,
        "a;b",
    ],
)
async def test_traversal_braces_quotes_and_newline_targets_are_refused_without_http(
    ctx: Context, target: str,
) -> None:
    route = respx.post(f"{URL}/graphql").mock(return_value=httpx.Response(200, json={"data": {}}))
    with pytest.raises(AdapterError) as refused:
        await UnraidAdapter().action("docker", "start", {"id": target}, CONFIG, {}, ctx)
    assert refused.value.code == "bad_param"
    assert plain_target(target) == ""
    assert len(route.calls) == 0


@respx.mock
@pytest.mark.parametrize("params", [{"id": ""}, {}, {"id": None}])
async def test_empty_target_is_refused_without_http(ctx: Context, params: dict) -> None:
    route = respx.post(f"{URL}/graphql").mock(return_value=httpx.Response(200, json={"data": {}}))
    with pytest.raises(AdapterError) as refused:
        await UnraidAdapter().action("docker", "start", params, CONFIG, {}, ctx)
    assert refused.value.code == "missing_param"
    assert len(route.calls) == 0


# ---------------------------------------------------------------------------
# Adapter: GraphQL errors, permission refusals and no fallback
# ---------------------------------------------------------------------------


@respx.mock
@pytest.mark.parametrize(
    ("fixture_key", "expected_code", "expected_message"),
    [
        ("graphql_forbidden", "permission", "Forbidden resource"),
        ("graphql_invalid_key", "auth_failed", "Invalid API key"),
        ("graphql_not_found", "not_found", "Container not found: example-missing"),
        ("graphql_failed", "action_failed", "Unable to start the container"),
    ],
)
async def test_graphql_errors_become_actionable_errors_with_no_fallback(
    ctx: Context, fixture_key: str, expected_code: str, expected_message: str,
) -> None:
    payload = load_fixture("action_responses.json")[fixture_key]
    route = respx.post(f"{URL}/graphql").mock(return_value=httpx.Response(200, json=payload))

    with pytest.raises(AdapterError) as refused:
        await UnraidAdapter().action("docker", "start", {"id": "example-missing"}, CONFIG, {}, ctx)

    assert refused.value.code == expected_code
    assert expected_message in refused.value.message
    assert refused.value.hint
    assert len(route.calls) == 1, "a refusal must not repeat or fall back to another request"


@respx.mock
async def test_http_403_permission_refusal_is_actionable_with_no_fallback(ctx: Context) -> None:
    route = respx.post(f"{URL}/graphql").mock(
        return_value=httpx.Response(403, json={"errors": [{"message": "Forbidden resource"}]}),
    )
    with pytest.raises(AdapterError) as refused:
        await UnraidAdapter().action("vms", "reboot", {"id": "example-vm"}, CONFIG, {}, ctx)
    assert refused.value.code == "auth_failed"
    assert "403" in refused.value.message
    assert "write" in refused.value.hint.lower()
    assert len(route.calls) == 1


@respx.mock
async def test_a_false_mutation_result_never_reports_success(ctx: Context) -> None:
    payload = load_fixture("action_responses.json")["docker_rejected"]
    route = respx.post(f"{URL}/graphql").mock(return_value=httpx.Response(200, json=payload))
    with pytest.raises(AdapterError) as refused:
        await UnraidAdapter().action("docker", "start", {"id": "example-running"}, CONFIG, {}, ctx)
    assert refused.value.code == "action_failed"
    assert len(route.calls) == 1


# ---------------------------------------------------------------------------
# Central policy registration and target validator
# ---------------------------------------------------------------------------


def test_registry_unraid_actions_match_the_adapter_allowlist() -> None:
    registered = set(action_security.REGISTRY["unraid"])
    assert registered == set(UNRAID_CONTROL_ACTIONS)
    assert registered == {"start", "stop", "restart", "update", "reboot"}
    assert set(CONTROL_MUTATIONS["docker"]) == {"start", "stop", "restart", "update"}
    assert set(CONTROL_MUTATIONS["vms"]) == {"start", "stop", "reboot"}
    for name in ("stop", "restart", "update", "reboot"):
        entry = action_security.policy_for("unraid", name)
        assert entry is not None and entry.risk == action_security.RISK_DESTRUCTIVE
    start = action_security.policy_for("unraid", "start")
    assert start is not None and start.risk == action_security.RISK_NORMAL
    for denied in ("removeContainer", "forceStop", "reset", "updateAllContainers", "parity"):
        assert action_security.policy_for("unraid", denied) is None


def test_denied_kinds_are_still_not_registrable() -> None:
    for kind in ("homeassistant", "adguard", "opnsense", "frigate"):
        with pytest.raises(ValueError):
            action_security.register_control(kind, {
                "start": action_security.ControlAction("start", action_security.RISK_NORMAL, lambda p, o: True),
            })
        assert kind not in action_security.REGISTRY


def test_unraid_target_validator_accepts_only_the_offered_plain_target() -> None:
    good = action_security.check_action_policy(
        kind="unraid", action_id="start", auth_kind="session", session=FRESH, permission="owner",
        idempotency_key="k", params={"id": "example-running"},
        offered=[("start", {"id": "example-running"}, [])],
    )
    assert good is not None and good.action == "start"

    for value in [
        "../example", "a/b", "a\\b", "a?b", "a:b", "{id}", '"id"', "'id'",
        "a\nb", "a b", "..", "", "x" * 129,
    ]:
        with pytest.raises(action_security.ActionPolicyRefused) as refused:
            action_security.check_action_policy(
                kind="unraid", action_id="start", auth_kind="session", session=FRESH, permission="owner",
                idempotency_key="k", params={"id": value},
                offered=[("start", {"id": value}, [])],
            )
        assert refused.value.code == "target_not_bound", value


# ---------------------------------------------------------------------------
# Route path: refusals with zero HTTP, and a recorded ActionJob
# ---------------------------------------------------------------------------


def test_route_refuses_excluded_actions_with_no_http(
    client: TestClient, quiet_collector: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_admin(client)
    _integration, _board, widget = _unraid_card(client)
    _offer_live(widget["id"], "start", {"id": "example-running"})
    _step_up(client)

    async def must_not_run(*args, **kwargs):
        raise AssertionError("collector.run_action must not be reached for an excluded action")

    monkeypatch.setattr(collector, "run_action", must_not_run)
    excluded = ["removeContainer", "forceStop", "reset", "updateAllContainers", "parity", "array.stop", "docker.start"]
    with respx.mock(assert_all_called=False) as router:
        for action_id in excluded:
            answer = _post_action(client, widget["id"], action_id, {"id": "example-running"}, key=f"no-{action_id}")
            assert answer.status_code == 400, (action_id, answer.text)
            assert answer.json()["detail"]["code"] == "no_such_action", action_id
        assert len(router.calls) == 0
    with db_session() as db:
        assert db.scalar(select(ActionJob)) is None


def test_route_refuses_bad_and_unoffered_targets_with_no_http(
    client: TestClient, quiet_collector: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_admin(client)
    _integration, _board, widget = _unraid_card(client)
    _step_up(client)

    async def must_not_run(*args, **kwargs):
        raise AssertionError("collector.run_action must not be reached for a refused target")

    monkeypatch.setattr(collector, "run_action", must_not_run)
    bad_values = [
        "../example", "a/b", "a\\b", "a?b", "a:b", "{id}", '"id"', "'id'",
        "line\nbreak", "", "..", "x" * 129,
    ]
    with respx.mock(assert_all_called=False) as router:
        for index, value in enumerate(bad_values):
            _offer_live(widget["id"], "start", {"id": value})
            answer = _post_action(client, widget["id"], "start", {"id": value}, key=f"bad-target-{index}")
            assert answer.status_code == 400, (value, answer.text)
            assert answer.json()["detail"]["code"] == "target_not_bound", value

        # An id that was not the one the card last read is refused too.
        _offer_live(widget["id"], "start", {"id": "example-running"})
        unoffered = _post_action(client, widget["id"], "start", {"id": "other-container"}, key="unoffered")
        assert unoffered.status_code == 400, unoffered.text
        assert unoffered.json()["detail"]["code"] == "target_not_bound"
        assert len(router.calls) == 0
    with db_session() as db:
        assert db.scalar(select(ActionJob)) is None


def test_a_view_only_board_member_cannot_run_an_unraid_control(
    client: TestClient, quiet_collector: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_admin(client)
    _integration, board, widget = _unraid_card(client)
    _offer_live(widget["id"], "start", {"id": "example-running"})
    sam = create_user(client, "sam")
    shared = client.put(
        f"/api/v1/boards/{board['slug']}/shares",
        json={"shares": [{"user_id": sam["id"], "level": "view"}]}, headers=CSRF,
    )
    assert shared.status_code == 200, shared.text
    member = TestClient(client.app)
    login(member, "sam", "another-long-password")
    _step_up(member, "another-long-password")

    async def must_not_run(*args, **kwargs):
        raise AssertionError("collector.run_action must not be reached for a viewer")

    monkeypatch.setattr(collector, "run_action", must_not_run)
    with respx.mock(assert_all_called=False) as router:
        answer = _post_action(member, widget["id"], "start", {"id": "example-running"}, key="viewer-key")
        assert answer.status_code == 403, answer.text
        assert answer.json()["detail"]["code"] == "forbidden"
        assert len(router.calls) == 0
    with db_session() as db:
        assert db.scalar(select(ActionJob)) is None


@respx.mock
def test_full_route_needs_step_up_and_idempotency_and_records_the_unraid_job(
    client: TestClient, quiet_collector: None,
) -> None:
    admin = setup_admin(client)
    integration, _board, widget = _unraid_card(client)
    params = _offer_live(widget["id"], "start", {"id": "example-running"})
    payload = load_fixture("action_responses.json")["docker_start"]
    route = respx.post(f"{URL}/graphql").mock(return_value=httpx.Response(200, json=payload))

    no_step_up = _post_action(client, widget["id"], "start", params, key="step-key")
    assert no_step_up.status_code == 403, no_step_up.text
    assert no_step_up.json()["detail"]["code"] == "step_up_required"
    assert len(route.calls) == 0

    _step_up(client)
    no_key = _post_action(client, widget["id"], "start", params, key=None)
    assert no_key.status_code == 400, no_key.text
    assert no_key.json()["detail"]["code"] == "idempotency_key_required"
    assert len(route.calls) == 0

    allowed = _post_action(client, widget["id"], "start", params, key="step-key")
    assert allowed.status_code == 200, allowed.text
    body = allowed.json()
    assert body["ok"] is True
    assert body["message"]
    job = body["job"]
    assert job["state"] == "succeeded"
    assert job["actor"] == "admin"
    assert job["user_id"] == admin["id"]
    assert job["action"] == "start"
    assert job["risk"] == action_security.RISK_NORMAL
    assert json.loads(job["target"]) == {"id": "example-running"}
    assert len(route.calls) == 1
    request_body = json.loads(route.calls[0].request.content)
    assert request_body["query"] == ALLOWED[("docker", "start")][0]
    assert request_body["variables"] == {"id": "example-running"}

    with db_session() as db:
        rows = list(db.scalars(select(ActionJob)))
        assert len(rows) == 1
        assert rows[0].actor == "admin" and rows[0].user_id == admin["id"]
        assert rows[0].integration_id == integration["id"]
        assert rows[0].action == "start" and rows[0].state == "succeeded"
