"""Durable records of infrastructure actions, safe to read after a restart.

A job starts ``queued``, may move to ``running`` while the service works on it,
and ends ``succeeded``, ``failed`` or ``interrupted``. The service only records;
it never starts an action, and recovery after a restart only marks unfinished
jobs ``interrupted``. Running an update or a backup twice is worse than saying
plainly that nobody knows whether it finished.

``idempotency_key`` is unique per account: the same key again returns the job
that already exists, with a flag saying it was not created now. Jobs without an
account (``user_id`` NULL) are deduplicated by the service query too.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as DbSessionType
from sqlalchemy.orm import object_session

from ..models import ActionJob, utcnow
from ..schemas import ActionJobPublic

logger = logging.getLogger("nexdeck.action_jobs")

STATES = ("queued", "running", "succeeded", "failed", "interrupted")
TERMINAL_STATES = ("succeeded", "failed", "interrupted")
DEFAULT_INTERRUPTED_MESSAGE = "Interrupted by a restart before it finished; it was not started again."

ACTOR_LIMIT = 120
ACTION_LIMIT = 80
TARGET_LIMIT = 600
RISK_LIMIT = 20
REMOTE_ID_LIMIT = 300
MESSAGE_LIMIT = 400
ERROR_CODE_LIMIT = 80
IDEMPOTENCY_LIMIT = 200
LOG_EXCERPT_LIMIT = 4000

#: Words that ask for a credential; the value after ``=``, ``:`` or ``is`` is masked.
_SECRET_WORDS = (
    r"(?:password|passwd|pwd|passphrase|token|secret|api[_-]?key|access[_-]?key|"
    r"private[_-]?key|key|cookie|set-cookie|authorization|credential)"
)
_ASSIGNMENT = re.compile(
    rf"""["']?\b{_SECRET_WORDS}\b["']?\s*(?:[:=]|\bis\b)\s*("[^"]*"|'[^']*'|[^\s,;]+)""",
    re.IGNORECASE,
)
_BEARER = re.compile(r"\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{4,}", re.IGNORECASE)


def redact(text: str) -> str:
    """Mask anything that looks like a password, token, key or cookie.

    Deliberately simple and conservative: a short excerpt with one value too
    many masked is fine, one secret left in a job log is not.
    """
    # First the scheme lines, so ``Authorization: Bearer <value>`` does not
    # leave the value behind after only the word "Bearer" was taken.
    masked = _BEARER.sub(lambda match: f"{match.group(1)} [redacted]", text)

    # Keep the key so the line still reads naturally: ``password: [redacted]``.
    def _mask(match: re.Match[str]) -> str:
        value = match.group(1)
        key_part = match.group(0)[: -len(value)].rstrip()
        return f"{key_part} [redacted]"

    return _ASSIGNMENT.sub(_mask, masked)


def _bounded(value: Any, limit: int) -> str:
    return str(value or "")[:limit]


def _target_text(target: Any) -> str:
    if isinstance(target, str):
        text = target
    else:
        try:
            text = json.dumps(target, ensure_ascii=False, sort_keys=True, default=str)
        except (TypeError, ValueError):
            text = str(target)
    return text[:TARGET_LIMIT]


def create_job(
    db: DbSessionType,
    *,
    user_id: int | None,
    actor: str,
    integration_id: int | None,
    action: str,
    target: Any,
    risk: str,
    idempotency_key: str,
) -> tuple[ActionJob, bool]:
    """Store a queued job, or return the existing one for the same key.

    Returns ``(job, created)``: ``created`` is False when an earlier job had
    this account and key, and then nothing was changed or added.
    """
    key = _bounded(idempotency_key, IDEMPOTENCY_LIMIT).strip()
    if not key:
        raise ValueError("An action job needs an idempotency key.")
    existing = db.scalar(
        select(ActionJob).where(ActionJob.user_id == user_id, ActionJob.idempotency_key == key)
    )
    if existing is not None:
        return existing, False
    job = ActionJob(
        user_id=user_id,
        actor=_bounded(actor, ACTOR_LIMIT),
        integration_id=integration_id,
        action=_bounded(action, ACTION_LIMIT),
        target=_target_text(target),
        risk=_bounded(risk, RISK_LIMIT),
        state="queued",
        idempotency_key=key,
    )
    db.add(job)
    try:
        db.commit()
    except IntegrityError:
        # Two requests with the same key raced past the read above; the
        # database kept one, and that one is the answer for both.
        db.rollback()
        existing = db.scalar(
            select(ActionJob).where(ActionJob.user_id == user_id, ActionJob.idempotency_key == key)
        )
        if existing is None:
            raise
        return existing, False
    db.refresh(job)
    return job, True


def mark_running(db: DbSessionType, job: ActionJob, *, message: str = "") -> ActionJob:
    """Move a job into ``running`` and remember when it started."""
    if job.state in TERMINAL_STATES:
        raise ValueError(f"Action job {job.id} already ended as {job.state}.")
    job.state = "running"
    if job.started_at is None:
        job.started_at = utcnow()
    if message:
        job.message = _bounded(message, MESSAGE_LIMIT)
    db.commit()
    return job


def mark_succeeded(db: DbSessionType, job: ActionJob, *, message: str = "") -> ActionJob:
    job.state = "succeeded"
    job.finished_at = utcnow()
    if message:
        job.message = _bounded(message, MESSAGE_LIMIT)
    job.error_code = ""
    db.commit()
    return job


def mark_failed(
    db: DbSessionType, job: ActionJob, *, message: str = "", error_code: str = ""
) -> ActionJob:
    """Keep both the readable message and the stable error code of a failure."""
    job.state = "failed"
    job.finished_at = utcnow()
    job.message = _bounded(message, MESSAGE_LIMIT)
    job.error_code = _bounded(error_code, ERROR_CODE_LIMIT)
    db.commit()
    return job


def mark_interrupted(
    db: DbSessionType, job: ActionJob, *, message: str = DEFAULT_INTERRUPTED_MESSAGE
) -> ActionJob:
    job.state = "interrupted"
    job.finished_at = utcnow()
    job.message = _bounded(message, MESSAGE_LIMIT)
    job.error_code = "interrupted"
    db.commit()
    return job


def set_remote_task_id(db: DbSessionType, job: ActionJob, remote_task_id: str) -> ActionJob:
    """Remember the service's own handle (a Proxmox UPID, an Unraid task id)."""
    job.remote_task_id = _bounded(remote_task_id, REMOTE_ID_LIMIT)
    db.commit()
    return job


def append_log(job: ActionJob, text: str) -> None:
    """Add a line to the bounded excerpt, with credentials masked first."""
    line = str(text or "")
    if not line:
        return
    cleaned = redact(line)
    combined = f"{job.log_excerpt}\n{cleaned}" if job.log_excerpt else cleaned
    job.log_excerpt = combined[-LOG_EXCERPT_LIMIT:]
    db = object_session(job)
    if db is not None:
        db.commit()


def recover_interrupted(db: DbSessionType) -> int:
    """Mark every queued or running job ``interrupted`` after a restart.

    Finished jobs are left exactly as they are, and nothing is queued or sent
    again: the caller learns how many records were changed, no action is run.
    """
    rows = list(db.scalars(select(ActionJob).where(ActionJob.state.in_(("queued", "running")))))
    now = utcnow()
    for job in rows:
        job.state = "interrupted"
        job.message = DEFAULT_INTERRUPTED_MESSAGE[:MESSAGE_LIMIT]
        job.error_code = "interrupted"
        job.finished_at = now
    if rows:
        db.commit()
        logger.warning("Marked %d unfinished action job(s) as interrupted after a restart.", len(rows))
    return len(rows)


def job_public(job: ActionJob) -> dict[str, Any]:
    """The plain, JSON-ready shape a route may return."""
    return ActionJobPublic(
        id=job.id,
        user_id=job.user_id,
        actor=job.actor,
        integration_id=job.integration_id,
        action=job.action,
        target=job.target,
        risk=job.risk,
        state=job.state,
        remote_task_id=job.remote_task_id,
        message=job.message,
        log_excerpt=job.log_excerpt,
        error_code=job.error_code,
        created_at=job.created_at.isoformat() if job.created_at else "",
        started_at=job.started_at.isoformat() if job.started_at else None,
        finished_at=job.finished_at.isoformat() if job.finished_at else None,
    ).model_dump()
