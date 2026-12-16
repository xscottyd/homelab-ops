"""Central action policy (P4.3): registry, session/step-up/idempotency, target binding and jobs."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.adapters.base import AdapterError, WidgetData
from app.adapters.docker import CONTAINER_ACTIONS, DockerAdapter
from app.adapters.proxmox import PROXMOX_CONTROL_ACTIONS
from app.db import db_session
from app.models import ActionJob, ActionLog, Session, utcnow
from app.services import action_security
from app.services import collector as collector_module
from app.services.collector import collector
from app.services.state import live

from .conftest import ADMIN, CSRF, create_user, login, setup_admin

FRESH = SimpleNamespace(kind="password", step_up_at=datetime.now(UTC), revoked=False)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _board(client: TestClient, name: str = "Wall") -> dict:
    answer = client.post("/api/v1/boards", json={"name": name}, headers=CSRF)
    assert answer.status_code == 201, answer.text
    return answer.json()


def _docker_card(client: TestClient, *, demo: bool = True) -> tuple[dict, dict, dict]:
    """An integration, board and docker.containers card on it."""
    integration = client.post(
        "/api/v1/integrations",
        json={"kind": "docker", "name": "Host", "config": {}, "demo": demo},
        headers=CSRF,
    )
    assert integration.status_code in (200, 201), integration.text
    board = _board(client)
    widget = client.post(
        f"/api/v1/pages/{board['pages'][0]['id']}/widgets",
        json={"kind": "docker.containers", "integration_id": integration.json()["id"]},
        headers=CSRF,
    )
    assert widget.status_code == 201, widget.text
    return integration.json(), board, widget.json()["widget"]


def _offered_action(client: TestClient, widget_id: int) -> tuple[str, dict]:
    refreshed = client.post(f"/api/v1/widgets/{widget_id}/refresh", headers=CSRF)
    assert refreshed.status_code == 200, refreshed.text
    for item in refreshed.json().get("items") or []:
        for action in item.get("actions") or []:
            return str(action["id"]), dict(action.get("params") or {})
    raise AssertionError("the demo card offered no action at all")


def _offer_live(widget_id: int, action_id: str = "start", params: dict | None = None) -> dict:
    """Put a fixed offered action in front of a card without contacting a service."""
    params = dict(params if params is not None else {"id": "c1"})
    live.set(widget_id, WidgetData(items=[{
        "id": params.get("id", "c1"), "title": "web", "subtitle": "Up 3 days", "state": "running",
        "actions": [{"id": action_id, "label": action_id.title(), "params": params}],
    }]))
    return params


def _step_up(client: TestClient, password: str = ADMIN["password"]) -> None:
    answer = client.post("/api/v1/auth/step-up", json={"password": password}, headers=CSRF)
    assert answer.status_code == 200, answer.text


def _post_action(client: TestClient, widget_id: int, action_id: str, params: dict, *,
                 key: str | None = "key-1", headers: dict | None = None):
    merged = {**CSRF, **(headers or {})}
    if key is not None:
        merged["Idempotency-Key"] = key
    return client.post(
        f"/api/v1/widgets/{widget_id}/actions/{action_id}",
        json={"params": params},
        headers=merged,
    )


@pytest.fixture
def quiet_collector(monkeypatch: pytest.MonkeyPatch) -> None:
    """No background refresh and no periodic loop during a policy test."""
    monkeypatch.setattr(collector, "running", False)
    monkeypatch.setattr(collector_module, "spawn", lambda *args, **kwargs: None)


@pytest.fixture
def adapter_spy(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Count calls to the Docker adapter's ``action`` method; never touch a network."""
    calls: list[str] = []

    async def action(self, widget_kind: str, action_id: str, params: dict, config: dict,
                     options: dict, ctx: object) -> str:
        calls.append(action_id)
        return f"Container {action_id} sent."

    monkeypatch.setattr(DockerAdapter, "action", action)
    return calls


def _session_rows_for(user_id: int) -> list[Session]:
    with db_session() as db:
        return list(db.scalars(select(Session).where(Session.user_id == user_id)))


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


def test_registry_holds_only_confirmed_docker_lifecycle_actions() -> None:
    assert set(action_security.REGISTRY) == {"docker", "unraid", "proxmox"}
    assert set(action_security.REGISTRY["docker"]) == set(CONTAINER_ACTIONS) | {"update"}
    assert set(action_security.REGISTRY["proxmox"]) == set(PROXMOX_CONTROL_ACTIONS)
    for name in ("start", "pause", "unpause"):
        entry = action_security.policy_for("docker", name)
        assert entry is not None
        assert entry.risk == action_security.RISK_NORMAL
        assert entry.action == name
        assert callable(entry.target_validator)
    for name in ("stop", "restart", "update"):
        entry = action_security.policy_for("docker", name)
        assert entry is not None
        assert entry.risk == action_security.RISK_DESTRUCTIVE
    assert action_security.policy_for("docker", "remove") is None
    assert action_security.policy_for("docker", "docker.start") is None
    assert action_security.is_controlled_kind("docker") is True
    assert action_security.is_controlled_kind("jsonapi") is False


def test_denied_kinds_cannot_be_registered_and_are_refused_for_any_action_name() -> None:
    for kind in ("homeassistant", "adguard", "opnsense", "frigate"):
        assert action_security.is_denied_kind(kind) is True
        assert kind not in action_security.REGISTRY
        with pytest.raises(ValueError):
            action_security.register_control(kind, {
                "start": action_security.ControlAction("start", action_security.RISK_NORMAL, lambda p, o: True),
            })
        for name in ("start", "light.turn_on", "disable", "reconfigure", "../x", "", "x" * 300):
            with pytest.raises(action_security.ActionPolicyRefused) as refused:
                action_security.check_action_policy(
                    kind=kind, action_id=name, auth_kind="session", session=FRESH, permission="owner",
                    idempotency_key="key", params={}, offered=[],
                )
            assert refused.value.code == "no_such_action"
            assert refused.value.status_code == 400


def test_later_slices_register_through_register_control() -> None:
    kind = "policy-test-kind"
    action_security.register_control(kind, {
        "probe": action_security.ControlAction("probe", action_security.RISK_NORMAL, lambda params, offered: True),
    })
    assert action_security.is_controlled_kind(kind) is True
    entry = action_security.policy_for(kind, "probe")
    assert entry is not None and entry.risk == action_security.RISK_NORMAL
    assert action_security.policy_for(kind, "other") is None
    with pytest.raises(ValueError):
        action_security.register_control(kind, {
            "bad/name": action_security.ControlAction("bad/name", action_security.RISK_NORMAL, lambda p, o: True),
        })
    with pytest.raises(ValueError):
        action_security.register_control(kind, {
            "other": action_security.ControlAction("other", "reckless", lambda p, o: True),
        })
    with pytest.raises(ValueError):
        action_security.register_control(kind, {})


def test_arbitrary_and_traversal_action_names_are_refused_by_policy() -> None:
    names = ["../volumes/prune?x=", "start/../stop", "docker.start", "", "x" * 300,
             "lock.unlock", "start?x=1", "../start", " start", "start\x00"]
    for name in names:
        assert action_security.policy_for("docker", name) is None
        with pytest.raises(action_security.ActionPolicyRefused) as refused:
            action_security.check_action_policy(
                kind="docker", action_id=name, auth_kind="session", session=FRESH, permission="owner",
                idempotency_key="key", params={"id": "c1"}, offered=[],
            )
        assert refused.value.code == "no_such_action", name


def test_ordinary_integration_actions_are_not_controlled() -> None:
    assert action_security.check_action_policy(
        kind="jsonapi", action_id="button:pause", auth_kind="kiosk", session=None, permission="view",
        idempotency_key=None, params={"hash": "abc"}, offered=[],
    ) is None


# ---------------------------------------------------------------------------
# Target binding
# ---------------------------------------------------------------------------


def test_target_validator_accepts_only_the_offered_plain_container() -> None:
    offered = {"id": "abc123"}
    good = action_security.check_action_policy(
        kind="docker", action_id="start", auth_kind="session", session=FRESH, permission="owner",
        idempotency_key="k", params={"id": "abc123"}, offered=[("start", offered, [])],
    )
    assert good is not None and good.action == "start"

    bad_targets = ["../volumes/prune?x=", "a/b", "a\\b", "a:b", "a?b", "..", "", "x" * 300,
                   "abc123:def", "abc123?x=1", "abc123/def"]
    for value in bad_targets:
        with pytest.raises(action_security.ActionPolicyRefused) as refused:
            action_security.check_action_policy(
                kind="docker", action_id="start", auth_kind="session", session=FRESH, permission="owner",
                idempotency_key="k", params={"id": value},
                offered=[("start", {"id": value}, [])],
            )
        assert refused.value.code == "target_not_bound", value


def test_unbound_and_forged_targets_are_refused_before_adapter(
    client: TestClient, quiet_collector: None, adapter_spy: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_admin(client)
    _integration, _board, widget = _docker_card(client, demo=False)
    _offer_live(widget["id"], "start", {"id": "abc123"})
    _step_up(client)

    async def must_not_run(*args, **kwargs):
        raise AssertionError("collector.run_action must not be reached on a policy refusal")

    monkeypatch.setattr(collector, "run_action", must_not_run)
    with respx.mock(assert_all_called=False) as router:
        unbound = _post_action(client, widget["id"], "start", {"id": "other"}, key="unbound")
        assert unbound.status_code == 400, unbound.text
        assert unbound.json()["detail"]["code"] == "target_not_bound"
        assert len(router.calls) == 0
    assert adapter_spy == []

    # A target the card itself offered but that is not a plain segment is still refused.
    _offer_live(widget["id"], "start", {"id": "../volumes/prune?x="})
    with respx.mock(assert_all_called=False) as router:
        forged = _post_action(client, widget["id"], "start", {"id": "../volumes/prune?x="}, key="forged")
        assert forged.status_code == 400, forged.text
        assert forged.json()["detail"]["code"] == "target_not_bound"
        assert len(router.calls) == 0
    assert adapter_spy == []


# ---------------------------------------------------------------------------
# Who may act: kiosk, API token, home session, missing board right
# ---------------------------------------------------------------------------


def test_kiosk_token_is_refused_with_no_outbound(
    client: TestClient, quiet_collector: None, adapter_spy: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_admin(client)
    _integration, board, widget = _docker_card(client)
    action_id, params = _offered_action(client, widget["id"])
    made = client.post(
        f"/api/v1/boards/{board['slug']}/kiosk-tokens",
        json={"name": "Hall", "allow_actions": True}, headers=CSRF,
    )
    assert made.status_code == 201, made.text

    async def must_not_run(*args, **kwargs):
        raise AssertionError("collector.run_action must not be reached on a policy refusal")

    monkeypatch.setattr(collector, "run_action", must_not_run)
    display = TestClient(client.app)
    with respx.mock(assert_all_called=False) as router:
        answer = _post_action(
            display, widget["id"], action_id, params, key="kiosk-key",
            headers={"X-Kiosk-Token": made.json()["token"]},
        )
        assert answer.status_code == 403, answer.text
        assert answer.json()["detail"]["code"] == "control_needs_session"
        assert len(router.calls) == 0
    assert adapter_spy == []


def test_api_token_is_refused_with_no_outbound(
    client: TestClient, quiet_collector: None, adapter_spy: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_admin(client)
    _integration, _board, widget = _docker_card(client)
    action_id, params = _offered_action(client, widget["id"])
    token = client.post("/api/v1/tokens", json={"name": "script", "scope": "full"}, headers=CSRF).json()["token"]

    async def must_not_run(*args, **kwargs):
        raise AssertionError("collector.run_action must not be reached on a policy refusal")

    monkeypatch.setattr(collector, "run_action", must_not_run)
    bare = TestClient(client.app)
    with respx.mock(assert_all_called=False) as router:
        answer = _post_action(
            bare, widget["id"], action_id, params, key="token-key",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert answer.status_code == 403, answer.text
        assert answer.json()["detail"]["code"] == "control_needs_session"
        assert len(router.calls) == 0
    assert adapter_spy == []


def test_home_network_passwordless_session_is_refused_with_no_outbound(
    client: TestClient, quiet_collector: None, adapter_spy: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_admin(client)
    kitchen = create_user(client, "kitchen")
    _integration, board, widget = _docker_card(client)
    action_id, params = _offered_action(client, widget["id"])
    configured = client.put(
        "/api/v1/settings/home-network",
        json={"enabled": True, "networks": ["192.168.1.0/24"], "user_id": kitchen["id"]},
        headers=CSRF,
    )
    assert configured.status_code == 200, configured.text
    shared = client.put(
        f"/api/v1/boards/{board['slug']}/shares",
        json={"shares": [{"user_id": kitchen["id"], "level": "act"}]}, headers=CSRF,
    )
    assert shared.status_code == 200, shared.text
    tablet = TestClient(client.app, client=("192.168.1.20", 50000))
    signed = tablet.post("/api/v1/auth/home", json={}, headers=CSRF)
    assert signed.status_code == 200, signed.text

    async def must_not_run(*args, **kwargs):
        raise AssertionError("collector.run_action must not be reached on a policy refusal")

    monkeypatch.setattr(collector, "run_action", must_not_run)
    with respx.mock(assert_all_called=False) as router:
        answer = _post_action(tablet, widget["id"], action_id, params, key="home-key")
        assert answer.status_code == 403, answer.text
        assert answer.json()["detail"]["code"] == "control_needs_session"
        assert len(router.calls) == 0
    assert adapter_spy == []


def test_a_signed_in_viewer_without_act_keeps_the_existing_refusal(
    client: TestClient, quiet_collector: None, adapter_spy: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_admin(client)
    _integration, board, widget = _docker_card(client)
    action_id, params = _offered_action(client, widget["id"])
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
        raise AssertionError("collector.run_action must not be reached on a policy refusal")

    monkeypatch.setattr(collector, "run_action", must_not_run)
    with respx.mock(assert_all_called=False) as router:
        answer = _post_action(member, widget["id"], action_id, params, key="viewer-key")
        assert answer.status_code == 403, answer.text
        assert answer.json()["detail"]["code"] == "forbidden"
        assert len(router.calls) == 0
    assert adapter_spy == []


# ---------------------------------------------------------------------------
# Step-up
# ---------------------------------------------------------------------------


def test_no_step_up_is_refused_then_a_fresh_step_up_lets_the_action_run(
    client: TestClient, quiet_collector: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = setup_admin(client)
    _integration, _board, widget = _docker_card(client)
    action_id, params = _offered_action(client, widget["id"])
    calls: list[tuple] = []
    original = collector.run_action

    async def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return await original(*args, **kwargs)

    monkeypatch.setattr(collector, "run_action", spy)
    with respx.mock(assert_all_called=False) as router:
        refused = _post_action(client, widget["id"], action_id, params, key="step-key")
        assert refused.status_code == 403, refused.text
        assert refused.json()["detail"]["code"] == "step_up_required"
        assert "password" in refused.json()["detail"]["message"].lower()
        assert calls == [] and len(router.calls) == 0

        _step_up(client)
        allowed = _post_action(client, widget["id"], action_id, params, key="step-key")
        assert allowed.status_code == 200, allowed.text
        body = allowed.json()
        assert body["ok"] is True and isinstance(body["message"], str) and body["message"]
        job = body["job"]
        assert job["state"] == "succeeded"
        assert job["actor"] == "admin"
        assert job["user_id"] == admin["id"]
        assert job["action"] == action_id
        entry = action_security.policy_for("docker", action_id)
        assert entry is not None and job["risk"] == entry.risk
        assert json.loads(job["target"]) == params
        assert len(calls) == 1 and len(router.calls) == 0


def test_expired_step_up_is_refused(client: TestClient, quiet_collector: None, monkeypatch: pytest.MonkeyPatch) -> None:
    admin = setup_admin(client)
    _integration, _board, widget = _docker_card(client)
    action_id, params = _offered_action(client, widget["id"])
    _step_up(client)
    with db_session() as db:
        row = db.scalar(select(Session).where(Session.user_id == admin["id"]).order_by(Session.id.desc()))
        assert row is not None
        row.step_up_at = utcnow() - timedelta(minutes=6)
        db.commit()

    async def must_not_run(*args, **kwargs):
        raise AssertionError("collector.run_action must not be reached on an expired step-up")

    monkeypatch.setattr(collector, "run_action", must_not_run)
    with respx.mock(assert_all_called=False) as router:
        refused = _post_action(client, widget["id"], action_id, params, key="expired-key")
        assert refused.status_code == 403, refused.text
        assert refused.json()["detail"]["code"] == "step_up_required"
        assert len(router.calls) == 0


# ---------------------------------------------------------------------------
# Idempotency key and jobs
# ---------------------------------------------------------------------------


def test_missing_or_malformed_idempotency_key_is_refused(
    client: TestClient, quiet_collector: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_admin(client)
    _integration, _board, widget = _docker_card(client)
    action_id, params = _offered_action(client, widget["id"])
    _step_up(client)

    async def must_not_run(*args, **kwargs):
        raise AssertionError("collector.run_action must not be reached without a valid idempotency key")

    monkeypatch.setattr(collector, "run_action", must_not_run)
    with respx.mock(assert_all_called=False) as router:
        for key in (None, "", "   ", "k" * 201, "bad key!", "semi;colon"):
            answer = _post_action(client, widget["id"], action_id, params, key=key)
            assert answer.status_code == 400, f"{key!r}: {answer.text}"
            assert answer.json()["detail"]["code"] == "idempotency_key_required", key
        assert len(router.calls) == 0


def test_replay_with_same_key_returns_the_earlier_job_and_calls_the_adapter_once(
    client: TestClient, quiet_collector: None, adapter_spy: list[str],
) -> None:
    admin = setup_admin(client)
    _integration, _board, widget = _docker_card(client, demo=False)
    params = _offer_live(widget["id"], "start", {"id": "c1"})
    _step_up(client)

    first = _post_action(client, widget["id"], "start", params, key="same-key")
    assert first.status_code == 200, first.text
    again = _post_action(client, widget["id"], "start", params, key="same-key")
    assert again.status_code == 200, again.text
    assert again.json()["job"]["id"] == first.json()["job"]["id"]
    assert again.json()["message"] == first.json()["message"]
    assert adapter_spy == ["start"], "the adapter ran once for one key"

    other_key = _post_action(client, widget["id"], "start", params, key="different-key")
    assert other_key.status_code == 200, other_key.text
    assert other_key.json()["job"]["id"] != first.json()["job"]["id"]
    assert adapter_spy == ["start", "start"], "a different key makes a new job"

    with db_session() as db:
        rows = list(db.scalars(select(ActionJob).order_by(ActionJob.id)))
        assert len(rows) == 2
        assert all(row.state == "succeeded" and row.actor == "admin" and row.user_id == admin["id"] for row in rows)


def test_adapter_failure_records_a_failed_job(client: TestClient, quiet_collector: None, monkeypatch: pytest.MonkeyPatch) -> None:
    setup_admin(client)
    _integration, _board, widget = _docker_card(client, demo=False)
    params = _offer_live(widget["id"], "start", {"id": "c1"})
    _step_up(client)

    async def exploded(self, widget_kind: str, action_id: str, params: dict, config: dict,
                       options: dict, ctx: object) -> str:
        raise AdapterError("Container exploded.", code="bad_param")

    monkeypatch.setattr(DockerAdapter, "action", exploded)
    answer = _post_action(client, widget["id"], "start", params, key="fail-key")
    assert answer.status_code == 400, answer.text
    detail = answer.json()["detail"]
    assert detail["code"] == "action_failed"
    assert detail["message"] == "Container exploded."
    assert detail["job"]["state"] == "failed"
    with db_session() as db:
        job = db.scalar(select(ActionJob))
        assert job is not None
        assert job.state == "failed" and job.error_code == "action_failed"
        assert job.message == "Container exploded."
        assert job.started_at is not None and job.finished_at is not None
        assert job.actor == "admin"
        logged = db.scalar(select(ActionLog))
        assert logged is not None and logged.ok is False


def test_job_read_routes_are_scoped_to_the_owner_or_an_admin(client: TestClient, quiet_collector: None) -> None:
    admin = setup_admin(client)
    _integration, _board, widget = _docker_card(client)
    action_id, params = _offered_action(client, widget["id"])
    _step_up(client)
    created: list[int] = []
    for key in ("job-one", "job-two", "job-three"):
        answer = _post_action(client, widget["id"], action_id, params, key=key)
        assert answer.status_code == 200, answer.text
        created.append(answer.json()["job"]["id"])

    one = client.get(f"/api/v1/action-jobs/{created[-1]}")
    assert one.status_code == 200, one.text
    assert one.json()["id"] == created[-1] and one.json()["user_id"] == admin["id"]
    assert client.get("/api/v1/action-jobs/999999").status_code == 404

    listed = client.get("/api/v1/action-jobs")
    assert listed.status_code == 200, listed.text
    jobs = listed.json()["jobs"]
    assert [job["id"] for job in jobs] == sorted(created, reverse=True)
    assert len(jobs) == 3

    sam = create_user(client, "sam")
    member = TestClient(client.app)
    login(member, "sam", "another-long-password")
    assert member.get(f"/api/v1/action-jobs/{created[0]}").status_code == 404
    assert member.get("/api/v1/action-jobs").json()["jobs"] == []

    create_user(client, "boss", role="admin")
    boss = TestClient(client.app)
    login(boss, "boss", "another-long-password")
    assert boss.get(f"/api/v1/action-jobs/{created[0]}").status_code == 200
    assert sam["id"] != admin["id"]
    assert len(_session_rows_for(admin["id"])) >= 1

    fresh = TestClient(client.app)
    assert fresh.get("/api/v1/action-jobs").status_code == 401
    assert fresh.get(f"/api/v1/action-jobs/{created[0]}").status_code == 401


def test_ordinary_actions_keep_their_response_shape_without_step_up_or_key(
    client: TestClient, quiet_collector: None,
) -> None:
    setup_admin(client)
    integration = client.post(
        "/api/v1/integrations",
        json={"kind": "metube", "name": "MeTube", "config": {"url": "http://metube.example.com"}, "demo": True},
        headers=CSRF,
    ).json()
    board = _board(client)
    widget = client.post(
        f"/api/v1/pages/{board['pages'][0]['id']}/widgets",
        json={"kind": "metube.fetch", "integration_id": integration["id"]}, headers=CSRF,
    ).json()["widget"]
    refreshed = client.post(f"/api/v1/widgets/{widget['id']}/refresh", headers=CSRF)
    assert refreshed.status_code == 200, refreshed.text
    action = next(one for one in refreshed.json()["actions"] if one.get("asks"))
    answer = client.post(
        f"/api/v1/widgets/{widget['id']}/actions/{action['id']}",
        json={"params": {**(action.get("params") or {}), "url": "https://videos.example.com/watch?v=abcdefg"}},
        headers=CSRF,
    )
    assert answer.status_code == 200, answer.text
    assert set(answer.json()) == {"ok", "message"}
    with db_session() as db:
        assert db.scalar(select(ActionJob)) is None
