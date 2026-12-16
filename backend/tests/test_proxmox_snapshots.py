"""Proxmox snapshots (P5.2), task tracking (P5.4) and control policy."""

from __future__ import annotations

import json
import re
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from urllib.parse import parse_qs, unquote

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.adapters import get_adapter
from app.adapters.base import Action, AdapterError, Ask, Context, WidgetData
from app.adapters.proxmox import PROXMOX_CONTROL_ACTIONS, ProxmoxAdapter
from app.db import db_session
from app.models import ActionJob
from app.services import action_security, proxmox_tasks
from app.services import collector as collector_module
from app.services.collector import collector
from app.services.proxmox_tasks import TaskStatus, parse_task_status, wait_for_task
from app.services.state import live

from .conftest import ADMIN, CSRF, setup_admin

URL = "https://pve.example.com:8006"
CONFIG = {
    "url": URL,
    "token_id": "nexdeck@pve!dashboard",
    "token_secret": "synthetic-secret",
}
UPID = "UPID:pve:0000ABCD:00000001:00000001:snapshot:101:root@pam:"
class _FreshSession:
    """A session whose step-up is fresh *now*, however long collection has taken.

    ⚠️ A fixed timestamp set at import goes stale in a long suite run (this file
    was collected minutes before it ran), and the policy then refused with
    ``step_up_required`` instead of exercising the target check.
    """
    kind = "password"
    revoked = False

    @property
    def step_up_at(self) -> datetime:
        return datetime.now(UTC)


FRESH = _FreshSession()
POST_PATTERN = rf"{re.escape(URL)}/api2/json/nodes/[A-Za-z0-9_.-]+/(?:qemu|lxc)/[0-9]+/snapshot"
STATUS_PATTERN = rf"{re.escape(URL)}/api2/json/nodes/[A-Za-z0-9_.-]+/tasks/.+/status"
CLUSTER_VM_PATTERN = rf"{re.escape(URL)}/api2/json/cluster/resources.*"


@pytest.fixture
def ctx() -> Context:
    return Context(httpx.AsyncClient(), integration_id=1, widget_id=1, cache={})


@pytest.fixture
def quiet_collector(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(collector, "running", False)
    monkeypatch.setattr(collector_module, "spawn", lambda *args, **kwargs: None)


def _post_snapshot(*, status: int = 200, payload: dict | None = None) -> respx.Route:
    return respx.post(url__regex=POST_PATTERN).mock(
        return_value=httpx.Response(status, json=payload if payload is not None else {"data": UPID})
    )


def _task_status(
    *, status_body: dict | None = None, http_status: int = 200
) -> respx.Route:
    body = status_body if status_body is not None else {
        "data": {"status": "stopped", "exitstatus": "OK", "upid": UPID, "node": "pve", "type": "snapshot", "pid": 1}
    }
    return respx.get(url__regex=STATUS_PATTERN).mock(return_value=httpx.Response(http_status, json=body))


def _snapshot_offer(params: dict | None = None) -> dict:
    target = dict(params if params is not None else {"node": "pve", "type": "qemu", "vmid": 101})
    return Action(
        id="snapshot",
        label="Take snapshot",
        icon="camera",
        confirm=True,
        params=target,
        asks=[Ask(name="snapname", label="Snapshot name", kind="text", max_length=40)],
    ).model_dump()


def _board(client: TestClient, name: str = "Wall") -> dict:
    answer = client.post("/api/v1/boards", json={"name": name}, headers=CSRF)
    assert answer.status_code == 201, answer.text
    return answer.json()


def _proxmox_card(
    client: TestClient, *, demo: bool = False, widget_kind: str = "guest"
) -> tuple[dict, dict, dict]:
    integration = client.post(
        "/api/v1/integrations",
        json={
            "kind": "proxmox",
            "name": "PVE",
            "config": {} if demo else CONFIG,
            "demo": demo,
        },
        headers=CSRF,
    )
    assert integration.status_code in (200, 201), integration.text
    board = _board(client)
    widget = client.post(
        f"/api/v1/pages/{board['pages'][0]['id']}/widgets",
        json={
            "kind": f"proxmox.{widget_kind}",
            "integration_id": integration.json()["id"],
            "options": {"which": "docker"},
        },
        headers=CSRF,
    )
    assert widget.status_code == 201, widget.text
    return integration.json(), board, widget.json()["widget"]


def _step_up(client: TestClient, password: str = ADMIN["password"]) -> None:
    answer = client.post("/api/v1/auth/step-up", json={"password": password}, headers=CSRF)
    assert answer.status_code == 200, answer.text


def _post_action(
    client: TestClient,
    widget_id: int,
    action_id: str,
    params: dict,
    *,
    key: str | None = "proxmox-key",
):
    headers = {**CSRF}
    if key is not None:
        headers[action_security.IDEMPOTENCY_HEADER] = key
    return client.post(
        f"/api/v1/widgets/{widget_id}/actions/{action_id}",
        json={"params": params},
        headers=headers,
    )


# ---------------------------------------------------------------------------
# P5.4 task status parsing and bounded polling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {"data": {"status": "running", "exitstatus": "", "upid": UPID}},
            TaskStatus(status="running", exitstatus="", ok=False, finished=False),
        ),
        (
            {"data": {"status": "stopped", "exitstatus": "OK", "upid": UPID}},
            TaskStatus(status="stopped", exitstatus="OK", ok=True, finished=True),
        ),
        (
            {"status": "stopped", "exitstatus": "OK"},
            TaskStatus(status="stopped", exitstatus="OK", ok=True, finished=True),
        ),
        (
            {"data": {"status": "stopped", "exitstatus": "WARNINGS: 2"}},
            TaskStatus(status="stopped", exitstatus="WARNINGS: 2", ok=False, finished=True),
        ),
        (
            {"data": {"status": "stopped", "exitstatus": "ERROR: snapshot failed"}},
            TaskStatus(status="stopped", exitstatus="ERROR: snapshot failed", ok=False, finished=True),
        ),
        (
            {"data": {"status": "stopped", "exitstatus": "unexpected"}},
            TaskStatus(status="stopped", exitstatus="unexpected", ok=False, finished=True),
        ),
    ],
)
def test_parse_task_status_distinguishes_running_ok_warnings_and_error(
    payload: dict, expected: TaskStatus
) -> None:
    parsed = parse_task_status(payload)
    assert parsed == expected
    assert parsed.warnings is expected.exitstatus.startswith("WARNINGS")


def test_parse_task_status_is_frozen_and_refuses_unknown_payload() -> None:
    with pytest.raises(AdapterError):
        parse_task_status({"data": None})  # type: ignore[arg-type]
    outcome = parse_task_status({"data": {"status": "running", "exitstatus": ""}})
    with pytest.raises(FrozenInstanceError):
        outcome.ok = True  # type: ignore[misc]


@respx.mock
async def test_wait_for_task_stops_at_deadline_and_returns_still_running(ctx: Context) -> None:
    route = respx.get(url__regex=STATUS_PATTERN).mock(
        return_value=httpx.Response(200, json={"data": {"status": "running", "exitstatus": ""}})
    )
    outcome = await wait_for_task(
        ctx, CONFIG, "pve", UPID, deadline_seconds=0.05, interval_seconds=0.01
    )
    assert outcome == TaskStatus(status="running", exitstatus="", ok=False, finished=False)
    assert outcome.ok is False and outcome.finished is False
    assert 1 <= route.call_count <= proxmox_tasks.MAX_TASK_POLLS
    request = route.calls[0].request
    assert request.headers.get("Authorization") == (
        "PVEAPIToken=nexdeck@pve!dashboard=synthetic-secret"
    )
    assert unquote(request.url.path) == f"/api2/json/nodes/pve/tasks/{UPID}/status"


@respx.mock
async def test_wait_for_task_never_polls_more_than_the_bound(ctx: Context) -> None:
    route = respx.get(url__regex=STATUS_PATTERN).mock(
        return_value=httpx.Response(200, json={"data": {"status": "running", "exitstatus": ""}})
    )
    outcome = await wait_for_task(
        ctx, CONFIG, "pve", UPID, deadline_seconds=999, interval_seconds=0
    )
    assert outcome.ok is False and outcome.finished is False
    assert route.call_count == proxmox_tasks.MAX_TASK_POLLS == 10


@respx.mock
async def test_wait_for_task_returns_warning_outcome_and_error_raises(ctx: Context) -> None:
    respx.get(url__regex=STATUS_PATTERN).mock(
        return_value=httpx.Response(
            200,
            json={"data": {"status": "stopped", "exitstatus": "WARNINGS: 1"}},
        )
    )
    warned = await wait_for_task(ctx, CONFIG, "pve", UPID, deadline_seconds=1, interval_seconds=0)
    assert warned.finished is True and warned.ok is False and warned.warnings is True

    respx.get(url__regex=STATUS_PATTERN).mock(
        return_value=httpx.Response(
            200,
            json={"data": {"status": "stopped", "exitstatus": "ERROR: storage refused"}},
        )
    )
    with pytest.raises(AdapterError) as failed:
        await wait_for_task(ctx, CONFIG, "pve", UPID, deadline_seconds=1, interval_seconds=0)
    assert failed.value.code == "task_failed"
    assert "ERROR: storage refused" in failed.value.message
    assert UPID in failed.value.message


@respx.mock
async def test_task_status_permission_refusal_becomes_a_clear_adapter_error(ctx: Context) -> None:
    respx.get(url__regex=STATUS_PATTERN).mock(return_value=httpx.Response(403, json={"data": None}))
    with pytest.raises(AdapterError) as failed:
        await wait_for_task(ctx, CONFIG, "pve", UPID, deadline_seconds=1, interval_seconds=0)
    assert failed.value.code == "auth_failed"
    assert "403" in failed.value.message
    assert "Sys.Audit" in failed.value.hint


# ---------------------------------------------------------------------------
# P5.2 snapshot action: exact paths, payloads and refusals
# ---------------------------------------------------------------------------


@respx.mock
async def test_qemu_snapshot_posts_exact_path_and_form_with_vmstate(ctx: Context) -> None:
    post = _post_snapshot()
    status = _task_status()
    message = await ProxmoxAdapter().action(
        "guest",
        "snapshot",
        {"node": "pve", "type": "qemu", "vmid": 101, "snapname": "before-upgrade", "vmstate": True},
        CONFIG,
        {},
        ctx,
    )
    assert "before-upgrade" in message and "taken" in message.lower()
    assert post.call_count == 1 and status.call_count == 1
    request = post.calls[0].request
    assert request.method == "POST"
    assert unquote(request.url.path) == "/api2/json/nodes/pve/qemu/101/snapshot"
    assert request.headers.get("Authorization") == (
        "PVEAPIToken=nexdeck@pve!dashboard=synthetic-secret"
    )
    assert "application/x-www-form-urlencoded" in request.headers.get("content-type", "")
    form = parse_qs(request.content.decode())
    assert form == {"snapname": ["before-upgrade"], "vmstate": ["1"]}
    status_request = status.calls[0].request
    assert unquote(status_request.url.path) == f"/api2/json/nodes/pve/tasks/{UPID}/status"


@respx.mock
async def test_lxc_snapshot_uses_lxc_path_and_never_sends_vmstate(ctx: Context) -> None:
    post = _post_snapshot()
    status = _task_status(
        status_body={"data": {"status": "stopped", "exitstatus": "OK", "upid": UPID}}
    )
    message = await ProxmoxAdapter().action(
        "guest",
        "snapshot",
        {"node": "pve-node", "type": "lxc", "vmid": 201, "snapname": "pre_lxc-1"},
        CONFIG,
        {},
        ctx,
    )
    assert "pre_lxc-1" in message and "taken" in message.lower()
    assert post.call_count == 1 and status.call_count == 1
    request = post.calls[0].request
    assert unquote(request.url.path) == "/api2/json/nodes/pve-node/lxc/201/snapshot"
    assert parse_qs(request.content.decode()) == {"snapname": ["pre_lxc-1"]}


@respx.mock
async def test_qemu_snapshot_without_vmstate_omits_the_field(ctx: Context) -> None:
    post = _post_snapshot()
    _task_status()
    await ProxmoxAdapter().action(
        "guest",
        "snapshot",
        {"node": "pve", "type": "qemu", "vmid": 101, "snapname": "nightly"},
        CONFIG,
        {},
        ctx,
    )
    assert parse_qs(post.calls[0].request.content.decode()) == {"snapname": ["nightly"]}


@respx.mock
async def test_lxc_snapshot_with_vmstate_is_refused_without_http(ctx: Context) -> None:
    post = _post_snapshot()
    status = _task_status()
    with pytest.raises(AdapterError) as failed:
        await ProxmoxAdapter().action(
            "guest",
            "snapshot",
            {"node": "pve", "type": "lxc", "vmid": 201, "snapname": "pre", "vmstate": True},
            CONFIG,
            {},
            ctx,
        )
    assert failed.value.code == "bad_param"
    assert "vmstate" in failed.value.message.lower()
    assert post.call_count == 0 and status.call_count == 0


@respx.mock
async def test_snapshot_warnings_are_reported_not_silently_ok(ctx: Context) -> None:
    post = _post_snapshot()
    status = _task_status(
        status_body={"data": {"status": "stopped", "exitstatus": "WARNINGS: 2", "upid": UPID}}
    )
    message = await ProxmoxAdapter().action(
        "guest",
        "snapshot",
        {"node": "pve", "type": "qemu", "vmid": 101, "snapname": "warned"},
        CONFIG,
        {},
        ctx,
    )
    assert "warnings" in message.lower() and "WARNINGS: 2" in message
    assert post.call_count == 1 and status.call_count == 1


@respx.mock
async def test_snapshot_timeout_message_says_still_running_and_carries_upid(
    ctx: Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    post = _post_snapshot()
    status = _task_status(
        status_body={"data": {"status": "running", "exitstatus": "", "upid": UPID}}
    )
    real = proxmox_tasks.wait_for_task

    async def short_deadline(*args, **kwargs):
        kwargs["deadline_seconds"] = 0.03
        kwargs["interval_seconds"] = 0.01
        return await real(*args, **kwargs)

    monkeypatch.setattr(proxmox_tasks, "wait_for_task", short_deadline)
    message = await ProxmoxAdapter().action(
        "guest",
        "snapshot",
        {"node": "pve", "type": "qemu", "vmid": 101, "snapname": "slow"},
        CONFIG,
        {},
        ctx,
    )
    assert "still running" in message.lower() and UPID in message
    assert "taken" not in message.lower()
    assert post.call_count == 1
    assert 1 <= status.call_count <= proxmox_tasks.MAX_TASK_POLLS


@respx.mock
@pytest.mark.parametrize(
    "action_id",
    ["rollback", "delete", "stop", "backup", "migrate", "resize", "arbitrary", "start", "shutdown", "reboot"],
)
async def test_refused_action_names_never_call_http(ctx: Context, action_id: str) -> None:
    post = _post_snapshot()
    status = _task_status()
    with pytest.raises(AdapterError) as failed:
        await ProxmoxAdapter().action(
            "guest",
            action_id,
            {"node": "pve", "type": "qemu", "vmid": 101, "snapname": "x"},
            CONFIG,
            {},
            ctx,
        )
    assert failed.value.code == "no_such_action"
    assert post.call_count == 0 and status.call_count == 0


@respx.mock
@pytest.mark.parametrize(
    "snapname",
    [
        "",
        " ",
        "has space",
        "..",
        "a/b",
        "a\\b",
        "a?b",
        "a.b",
        "a;b",
        "a" * 41,
        "1starts-with-digit",
        "-starts-with-hyphen",
        "äbc",
        None,
        42,
    ],
)
async def test_invalid_snapshot_names_are_refused_without_http(ctx: Context, snapname: object) -> None:
    post = _post_snapshot()
    status = _task_status()
    with pytest.raises(AdapterError) as failed:
        await ProxmoxAdapter().action(
            "guest",
            "snapshot",
            {"node": "pve", "type": "qemu", "vmid": 101, "snapname": snapname},
            CONFIG,
            {},
            ctx,
        )
    assert failed.value.code == "bad_param"
    assert post.call_count == 0 and status.call_count == 0


@respx.mock
@pytest.mark.parametrize(
    "params",
    [
        {"node": "pve", "type": "qemu", "vmid": "101", "snapname": "ok"},
        {"node": "pve", "type": "qemu", "vmid": 0, "snapname": "ok"},
        {"node": "pve", "type": "qemu", "vmid": -1, "snapname": "ok"},
        {"node": "pve", "type": "qemu", "vmid": 1.5, "snapname": "ok"},
        {"node": "pve", "type": "qemu", "vmid": True, "snapname": "ok"},
        {"node": "pve", "type": "qemu", "vmid": "10a", "snapname": "ok"},
        {"node": "pve", "type": "qemu", "vmid": None, "snapname": "ok"},
        {"node": "../pve", "type": "qemu", "vmid": 101, "snapname": "ok"},
        {"node": "pve/x", "type": "qemu", "vmid": 101, "snapname": "ok"},
        {"node": "pve?x=1", "type": "qemu", "vmid": 101, "snapname": "ok"},
        {"node": "pve\nx", "type": "qemu", "vmid": 101, "snapname": "ok"},
        {"node": "-pve", "type": "qemu", "vmid": 101, "snapname": "ok"},
        {"node": "", "type": "qemu", "vmid": 101, "snapname": "ok"},
        {"node": "pve", "type": "unknown", "vmid": 101, "snapname": "ok"},
        {"node": "pve", "type": "QEMU", "vmid": 101, "snapname": "ok"},
        {"node": "pve", "type": "", "vmid": 101, "snapname": "ok"},
    ],
)
async def test_bad_target_is_refused_without_http(ctx: Context, params: dict) -> None:
    post = _post_snapshot()
    status = _task_status()
    with pytest.raises(AdapterError) as failed:
        await ProxmoxAdapter().action("guest", "snapshot", params, CONFIG, {}, ctx)
    assert failed.value.code in ("bad_param", "missing_param")
    assert post.call_count == 0 and status.call_count == 0


@respx.mock
async def test_http_403_permission_refusal_is_actionable_with_no_retry(ctx: Context) -> None:
    post = _post_snapshot(status=403, payload={"data": None, "message": "Permission check failed"})
    status = _task_status()
    with pytest.raises(AdapterError) as failed:
        await ProxmoxAdapter().action(
            "guest",
            "snapshot",
            {"node": "pve", "type": "qemu", "vmid": 101, "snapname": "pre"},
            CONFIG,
            {},
            ctx,
        )
    assert failed.value.code == "auth_failed"
    assert "403" in failed.value.message
    assert "VM.Snapshot" in failed.value.hint
    assert post.call_count == 1 and status.call_count == 0


@respx.mock
async def test_task_error_is_raised_and_the_mutation_is_not_retried(ctx: Context) -> None:
    post = _post_snapshot()
    status = _task_status(
        status_body={"data": {"status": "stopped", "exitstatus": "ERROR: snapshot failed", "upid": UPID}}
    )
    with pytest.raises(AdapterError) as failed:
        await ProxmoxAdapter().action(
            "guest",
            "snapshot",
            {"node": "pve", "type": "qemu", "vmid": 101, "snapname": "pre"},
            CONFIG,
            {},
            ctx,
        )
    assert failed.value.code == "task_failed"
    assert "ERROR: snapshot failed" in failed.value.message
    assert UPID in failed.value.message
    assert post.call_count == 1, "a failed task must not resend the snapshot mutation"
    assert status.call_count == 1


@respx.mock
async def test_missing_upid_is_not_success(ctx: Context) -> None:
    post = _post_snapshot(payload={"data": None})
    status = _task_status()
    with pytest.raises(AdapterError) as failed:
        await ProxmoxAdapter().action(
            "guest",
            "snapshot",
            {"node": "pve", "type": "qemu", "vmid": 101, "snapname": "pre"},
            CONFIG,
            {},
            ctx,
        )
    assert failed.value.code == "action_failed"
    assert post.call_count == 1 and status.call_count == 0


# ---------------------------------------------------------------------------
# Guest card offer, target validator and registry equality
# ---------------------------------------------------------------------------


@respx.mock
async def test_guest_card_offers_snapshot_from_the_latest_read(ctx: Context) -> None:
    respx.get(url__regex=CLUSTER_VM_PATTERN).mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "vmid": 101,
                        "name": "docker",
                        "node": "pve",
                        "type": "qemu",
                        "status": "running",
                        "cpu": 0.1,
                        "mem": 1024,
                        "maxmem": 2048,
                    }
                ]
            },
        )
    )
    data = await get_adapter("proxmox").fetch("guest", CONFIG, {"which": "docker"}, ctx)
    assert len(data.actions) == 1
    action = data.actions[0]
    assert action.id == "snapshot"
    assert action.label == "Take snapshot"
    assert action.confirm is True and action.danger is False
    assert action.params == {"node": "pve", "type": "qemu", "vmid": 101}
    assert [one.name for one in action.asks] == ["snapname"]
    assert action.asks[0].max_length == 40


@respx.mock
async def test_guest_card_with_unknown_type_offers_no_guess(ctx: Context) -> None:
    respx.get(url__regex=CLUSTER_VM_PATTERN).mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {"vmid": 101, "name": "docker", "node": "pve", "type": "unknown", "status": "running"}
                ]
            },
        )
    )
    data = await get_adapter("proxmox").fetch("guest", CONFIG, {"which": "docker"}, ctx)
    assert data.actions == []


def test_registry_proxmox_actions_match_the_adapter_allowlist() -> None:
    registered = set(action_security.REGISTRY["proxmox"])
    assert registered == set(PROXMOX_CONTROL_ACTIONS) == {"snapshot"}
    entry = action_security.policy_for("proxmox", "snapshot")
    assert entry is not None and entry.risk == action_security.RISK_NORMAL
    for denied in ("rollback", "delete", "stop", "backup", "migrate", "resize"):
        assert action_security.policy_for("proxmox", denied) is None


def test_proxmox_target_validator_binds_the_offered_guest_and_ask() -> None:
    offered_target = {"node": "pve", "type": "qemu", "vmid": 101}
    ask = Ask(name="snapname", label="Snapshot name", kind="text", max_length=40)
    accepted = action_security.check_action_policy(
        kind="proxmox",
        action_id="snapshot",
        auth_kind="session",
        session=FRESH,
        permission="owner",
        idempotency_key="key",
        params={**offered_target, "snapname": "before-upgrade"},
        offered=[("snapshot", offered_target, [ask])],
    )
    assert accepted is not None and accepted.action == "snapshot"

    bad = [
        ({**offered_target, "vmid": 102, "snapname": "x"}, offered_target),
        ({**offered_target, "node": "../pve", "snapname": "x"}, {**offered_target, "node": "../pve"}),
        ({**offered_target, "vmid": 0, "snapname": "x"}, {**offered_target, "vmid": 0}),
        ({**offered_target, "vmid": True, "snapname": "x"}, {**offered_target, "vmid": True}),
        ({**offered_target, "type": "unknown", "snapname": "x"}, {**offered_target, "type": "unknown"}),
        ({**offered_target, "snapname": "x", "extra": "y"}, offered_target),
        (offered_target, offered_target),  # declared blank missing
    ]
    for params, offered_params in bad:
        with pytest.raises(action_security.ActionPolicyRefused) as refused:
            action_security.check_action_policy(
                kind="proxmox",
                action_id="snapshot",
                auth_kind="session",
                session=FRESH,
                permission="owner",
                idempotency_key="key",
                params=params,
                offered=[("snapshot", offered_params, [ask])],
            )
        assert refused.value.code == "target_not_bound"


# ---------------------------------------------------------------------------
# Route path: step-up, idempotency, ActionJob, remote_task_id and demo honesty
# ---------------------------------------------------------------------------


def test_route_refuses_unoffered_snapshot_target_with_no_http(
    client: TestClient, quiet_collector: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup_admin(client)
    _integration, _board, widget = _proxmox_card(client)
    target = {"node": "pve", "type": "qemu", "vmid": 101}
    live.set(widget["id"], WidgetData(actions=[Action.model_validate(_snapshot_offer(target))]))
    _step_up(client)

    async def must_not_run(*args, **kwargs):
        raise AssertionError("collector.run_action must not be reached for an unoffered target")

    monkeypatch.setattr(collector, "run_action", must_not_run)
    with respx.mock(assert_all_called=False) as router:
        unoffered = _post_action(
            client,
            widget["id"],
            "snapshot",
            {**target, "vmid": 102, "snapname": "pre"},
            key="unoffered",
        )
        assert unoffered.status_code == 400, unoffered.text
        assert unoffered.json()["detail"]["code"] == "target_not_bound"

        forged_target = {"node": "../pve", "type": "qemu", "vmid": 101}
        live.set(
            widget["id"],
            WidgetData(actions=[Action.model_validate(_snapshot_offer(forged_target))]),
        )
        forged = _post_action(
            client,
            widget["id"],
            "snapshot",
            {**forged_target, "snapname": "pre"},
            key="forged",
        )
        assert forged.status_code == 400, forged.text
        assert forged.json()["detail"]["code"] == "target_not_bound"
        assert len(router.calls) == 0
    with db_session() as db:
        assert db.scalar(select(ActionJob)) is None


@respx.mock
def test_route_needs_step_up_and_idempotency_and_records_the_proxmox_job(
    client: TestClient, quiet_collector: None
) -> None:
    admin = setup_admin(client)
    integration, _board, widget = _proxmox_card(client)
    cluster = respx.get(url__regex=CLUSTER_VM_PATTERN).mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "vmid": 101,
                        "name": "docker",
                        "node": "pve",
                        "type": "qemu",
                        "status": "running",
                        "cpu": 0.1,
                        "mem": 1024,
                        "maxmem": 2048,
                    }
                ]
            },
        )
    )
    refreshed = client.post(f"/api/v1/widgets/{widget['id']}/refresh", headers=CSRF)
    assert refreshed.status_code == 200, refreshed.text
    action = next(one for one in refreshed.json()["actions"] if one["id"] == "snapshot")
    params = {**action["params"], "snapname": "before-upgrade"}
    assert cluster.call_count == 1
    post = _post_snapshot()
    status = _task_status()

    no_step_up = _post_action(client, widget["id"], "snapshot", params, key="snap-key")
    assert no_step_up.status_code == 403, no_step_up.text
    assert no_step_up.json()["detail"]["code"] == "step_up_required"
    assert post.call_count == 0 and status.call_count == 0

    _step_up(client)
    no_key = _post_action(client, widget["id"], "snapshot", params, key=None)
    assert no_key.status_code == 400, no_key.text
    assert no_key.json()["detail"]["code"] == "idempotency_key_required"
    assert post.call_count == 0 and status.call_count == 0

    allowed = _post_action(client, widget["id"], "snapshot", params, key="snap-key")
    assert allowed.status_code == 200, allowed.text
    body = allowed.json()
    assert body["ok"] is True
    assert "before-upgrade" in body["message"] and "taken" in body["message"].lower()
    job = body["job"]
    assert job["state"] == "succeeded"
    assert job["actor"] == "admin"
    assert job["user_id"] == admin["id"]
    assert job["action"] == "snapshot"
    assert job["risk"] == action_security.RISK_NORMAL
    assert json.loads(job["target"]) == params
    assert job["remote_task_id"] == UPID
    assert post.call_count == 1 and status.call_count == 1

    with db_session() as db:
        rows = list(db.scalars(select(ActionJob)))
        assert len(rows) == 1
        assert rows[0].actor == "admin" and rows[0].user_id == admin["id"]
        assert rows[0].integration_id == integration["id"]
        assert rows[0].action == "snapshot" and rows[0].state == "succeeded"
        assert rows[0].remote_task_id == UPID


@respx.mock
def test_route_refuses_rollback_with_no_http_and_no_job(
    client: TestClient, quiet_collector: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup_admin(client)
    _integration, _board, widget = _proxmox_card(client)
    target = {"node": "pve", "type": "qemu", "vmid": 101}
    live.set(widget["id"], WidgetData(actions=[Action.model_validate(_snapshot_offer(target))]))
    _step_up(client)

    async def must_not_run(*args, **kwargs):
        raise AssertionError("collector.run_action must not be reached for rollback")

    monkeypatch.setattr(collector, "run_action", must_not_run)
    with respx.mock(assert_all_called=False) as router:
        answer = _post_action(
            client, widget["id"], "rollback", {**target, "snapname": "pre"}, key="rollback-key"
        )
        assert answer.status_code == 400, answer.text
        assert answer.json()["detail"]["code"] == "no_such_action"
        assert len(router.calls) == 0
    with db_session() as db:
        assert db.scalar(select(ActionJob)) is None


@respx.mock
def test_demo_widget_does_not_claim_a_snapshot_was_taken(
    client: TestClient, quiet_collector: None
) -> None:
    setup_admin(client)
    _integration, _board, widget = _proxmox_card(client, demo=True)
    refreshed = client.post(f"/api/v1/widgets/{widget['id']}/refresh", headers=CSRF)
    assert refreshed.status_code == 200, refreshed.text
    action = next(one for one in refreshed.json()["actions"] if one["id"] == "snapshot")
    params = {**action["params"], "snapname": "demo-snap"}
    _step_up(client)
    with respx.mock(assert_all_called=False) as router:
        answer = _post_action(client, widget["id"], "snapshot", params, key="demo-key")
        assert answer.status_code == 200, answer.text
        assert len(router.calls) == 0
    body = answer.json()
    assert "demo mode" in body["message"].lower()
    assert "would have run" in body["message"].lower()
    assert "taken" not in body["message"].lower()
    assert body["job"]["remote_task_id"] == ""
