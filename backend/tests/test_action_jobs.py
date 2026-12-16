"""Durable action jobs: idempotency, state transitions, bounded logs and restart recovery."""

from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select

from app import migrations
from app.db import db_session, get_engine
from app.migrations import MIGRATIONS, schema_version
from app.models import ActionJob
from app.services import action_jobs

from .conftest import create_user, setup_admin


def _create(db, **overrides):  # noqa: ANN001, ANN003
    fields = {
        "user_id": None,
        "actor": "alice",
        "integration_id": 4,
        "action": "start",
        "target": {"kind": "docker", "id": "container-1"},
        "risk": "low",
        "idempotency_key": "key-1",
    }
    fields.update(overrides)
    return action_jobs.create_job(db, **fields)


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------


def test_a_fresh_database_has_the_action_jobs_table_and_the_step_up_column(client: TestClient) -> None:
    engine = get_engine()
    names = set(inspect(engine).get_table_names())
    assert "action_jobs" in names
    columns = {column["name"] for column in inspect(engine).get_columns("action_jobs")}
    assert {
        "id", "user_id", "actor", "integration_id", "action", "target", "risk", "state",
        "remote_task_id", "message", "log_excerpt", "error_code", "idempotency_key",
        "created_at", "started_at", "finished_at",
    } <= columns
    session_columns = {column["name"] for column in inspect(engine).get_columns("sessions")}
    assert "step_up_at" in session_columns
    assert schema_version() == max(version for version, _name, _step in MIGRATIONS) >= 36


def test_the_action_jobs_table_comes_to_an_old_database(tmp_path) -> None:  # noqa: ANN001
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as connection:
        migrations._action_jobs_table(connection)
        migrations._action_jobs_table(connection)  # a second run changes nothing
        assert "action_jobs" in set(inspect(connection).get_table_names())


# ---------------------------------------------------------------------------
# Creating and idempotency
# ---------------------------------------------------------------------------


def test_a_job_is_created_queued_and_a_repeat_returns_the_same_job(client: TestClient) -> None:
    with db_session() as db:
        job, created = _create(db)
        assert created is True
        assert job.id is not None
        assert job.state == "queued"
        assert job.actor == "alice"
        assert job.integration_id == 4
        assert job.action == "start"
        assert job.risk == "low"
        assert job.remote_task_id == ""
        assert job.message == ""
        assert job.error_code == ""
        assert job.log_excerpt == ""
        assert isinstance(job.created_at, datetime)
        assert job.created_at.tzinfo is not None
        assert job.started_at is None and job.finished_at is None

        same, created_again = _create(db, action="destroy", actor="someone-else")
        assert created_again is False
        assert same.id == job.id
        assert same.action == "start" and same.actor == "alice", "the earlier job is not rewritten"
        assert len(list(db.scalars(select(ActionJob)))) == 1


def test_the_idempotency_key_is_scoped_to_the_account(client: TestClient) -> None:
    setup_admin(client)
    admin_id = client.get("/api/v1/auth/me").json()["id"]
    sam = create_user(client, "sam")
    with db_session() as db:
        first, made = _create(db, user_id=admin_id, idempotency_key="same-key")
        assert made is True
        second, made = _create(db, user_id=sam["id"], idempotency_key="same-key")
        assert made is True
        assert second.id != first.id
        again, made = _create(db, user_id=admin_id, idempotency_key="same-key")
        assert made is False and again.id == first.id


def test_an_action_job_needs_an_idempotency_key(client: TestClient) -> None:
    with db_session() as db:
        with pytest.raises(ValueError):
            _create(db, idempotency_key="   ")


# ---------------------------------------------------------------------------
# State transitions
# ---------------------------------------------------------------------------


def test_state_transitions_record_times_and_failure_details(client: TestClient) -> None:
    with db_session() as db:
        job, _ = _create(db, idempotency_key="running-job")
        action_jobs.mark_running(db, job, message="started")
        assert job.state == "running"
        assert job.started_at is not None and job.finished_at is None
        assert job.message == "started"

        action_jobs.set_remote_task_id(db, job, "UPID:pve:0001:task")
        assert job.remote_task_id == "UPID:pve:0001:task"

        action_jobs.mark_succeeded(db, job, message="done")
        assert job.state == "succeeded"
        assert job.finished_at is not None
        assert job.message == "done"
        assert job.error_code == ""
        with pytest.raises(ValueError):
            action_jobs.mark_running(db, job)

        failed, _ = _create(db, idempotency_key="failed-job")
        action_jobs.mark_running(db, failed)
        action_jobs.mark_failed(db, failed, message="disk full", error_code="remote_error")
        assert failed.state == "failed"
        assert failed.message == "disk full"
        assert failed.error_code == "remote_error"
        assert failed.finished_at is not None

        interrupted, _ = _create(db, idempotency_key="interrupted-job")
        action_jobs.mark_interrupted(db, interrupted, message="process stopped")
        assert interrupted.state == "interrupted"
        assert interrupted.message == "process stopped"
        assert interrupted.error_code == "interrupted"
        assert interrupted.finished_at is not None


def test_messages_and_remote_ids_are_bounded(client: TestClient) -> None:
    with db_session() as db:
        job, _ = _create(db, idempotency_key="bounded", action="a" * 500, target="t" * 4000)
        assert len(job.action) == action_jobs.ACTION_LIMIT
        assert len(job.target) == action_jobs.TARGET_LIMIT
        action_jobs.set_remote_task_id(db, job, "r" * 1000)
        assert len(job.remote_task_id) == action_jobs.REMOTE_ID_LIMIT
        action_jobs.mark_failed(db, job, message="m" * 1000, error_code="e" * 500)
        assert len(job.message) == action_jobs.MESSAGE_LIMIT
        assert len(job.error_code) == action_jobs.ERROR_CODE_LIMIT


# ---------------------------------------------------------------------------
# Logs
# ---------------------------------------------------------------------------


def test_log_excerpt_is_bounded_and_secrets_are_masked(client: TestClient) -> None:
    with db_session() as db:
        job, _ = _create(db, idempotency_key="log-job")
        action_jobs.append_log(job, "password=hunter2")
        action_jobs.append_log(job, "Authorization: Bearer abcdef123456")
        action_jobs.append_log(job, '{"api_key": "sk-secret-value", "cookie": "sid=xyz"}')
        action_jobs.append_log(job, "token is tok_abc")
        action_jobs.append_log(job, "secret: top-secret-word")
        excerpt = job.log_excerpt
        for secret in ("hunter2", "abcdef123456", "sk-secret-value", "sid=xyz", "tok_abc", "top-secret-word"):
            assert secret not in excerpt, secret
        assert excerpt.count("[redacted]") >= 5
        assert "password" in excerpt and "Authorization" in excerpt

        for number in range(100):
            action_jobs.append_log(job, f"line {number} " + "x" * 100)
        assert len(job.log_excerpt) <= action_jobs.LOG_EXCERPT_LIMIT
        assert "line 99" in job.log_excerpt
        assert "line 0 " not in job.log_excerpt


def test_redact_leaves_ordinary_text_alone() -> None:
    assert action_jobs.redact("started container web-1") == "started container web-1"


# ---------------------------------------------------------------------------
# Restart recovery
# ---------------------------------------------------------------------------


def test_recover_interrupted_marks_only_unfinished_jobs_and_never_reruns(client: TestClient) -> None:
    with db_session() as db:
        queued, _ = _create(db, idempotency_key="q", action="start")
        running, _ = _create(db, idempotency_key="r", action="update")
        action_jobs.mark_running(db, running, message="working")
        action_jobs.set_remote_task_id(db, running, "UPID:pve:0002:update")
        succeeded, _ = _create(db, idempotency_key="s", action="backup")
        action_jobs.mark_succeeded(db, succeeded, message="all good")
        failed, _ = _create(db, idempotency_key="f", action="restart")
        action_jobs.mark_failed(db, failed, message="refused", error_code="remote_error")
        finished_at = failed.finished_at
        count_before = len(list(db.scalars(select(ActionJob))))

        changed = action_jobs.recover_interrupted(db)
        assert changed == 2

        db.expire_all()
        for key in ("q", "r"):
            job = db.scalar(select(ActionJob).where(ActionJob.idempotency_key == key))
            assert job is not None
            assert job.state == "interrupted"
            assert job.message == action_jobs.DEFAULT_INTERRUPTED_MESSAGE
            assert job.error_code == "interrupted"
            assert job.finished_at is not None
        queued_after = db.scalar(select(ActionJob).where(ActionJob.idempotency_key == "q"))
        running_after = db.scalar(select(ActionJob).where(ActionJob.idempotency_key == "r"))
        assert queued_after is not None and queued_after.action == "start"
        assert running_after is not None
        assert running_after.id == running.id and running_after.action == "update"
        assert running_after.remote_task_id == "UPID:pve:0002:update", "the handle stays for a person to look up"

        succeeded_after = db.scalar(select(ActionJob).where(ActionJob.idempotency_key == "s"))
        failed_after = db.scalar(select(ActionJob).where(ActionJob.idempotency_key == "f"))
        assert succeeded_after is not None and succeeded_after.state == "succeeded"
        assert succeeded_after.message == "all good"
        assert failed_after is not None and failed_after.state == "failed"
        assert failed_after.message == "refused" and failed_after.error_code == "remote_error"
        assert failed_after.finished_at == finished_at
        assert len(list(db.scalars(select(ActionJob)))) == count_before, "nothing new was queued"

        interrupted_at = running_after.finished_at
        assert action_jobs.recover_interrupted(db) == 0
        again = db.scalar(select(ActionJob).where(ActionJob.idempotency_key == "r"))
        assert again is not None and again.finished_at == interrupted_at
        assert queued.id != running.id


# ---------------------------------------------------------------------------
# Public shape
# ---------------------------------------------------------------------------


def test_job_public_has_the_documented_keys_and_no_extra_fields(client: TestClient) -> None:
    with db_session() as db:
        job, _ = _create(db, idempotency_key="public", action="snapshot", target="pve/vm/100", risk="high")
        action_jobs.mark_running(db, job, message="started")
        action_jobs.set_remote_task_id(db, job, "UPID:snap")
        action_jobs.append_log(job, "password=hidden")
        action_jobs.mark_failed(db, job, message="failed", error_code="snapshot_failed")
        public = action_jobs.job_public(job)
        assert set(public) == {
            "id", "user_id", "actor", "integration_id", "action", "target", "risk", "state",
            "remote_task_id", "message", "log_excerpt", "error_code",
            "created_at", "started_at", "finished_at",
        }
        assert public["state"] == "failed"
        assert public["error_code"] == "snapshot_failed"
        assert public["remote_task_id"] == "UPID:snap"
        assert "hidden" not in public["log_excerpt"]
        assert "[redacted]" in public["log_excerpt"]
        assert isinstance(public["created_at"], str) and isinstance(public["started_at"], str)
        assert isinstance(public["finished_at"], str)
        assert datetime.fromisoformat(public["created_at"])
