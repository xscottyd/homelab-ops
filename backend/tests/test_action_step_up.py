"""Step-up confirmation for control actions: storage, API, expiry and invalidation."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import jwt
import pyotp
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text

from app import migrations
from app.db import db_session
from app.deps import COOKIE_NAME
from app.models import PasswordReset, Session, User, utcnow
from app.security import (
    ALGORITHM,
    STEP_UP_SECONDS,
    UNUSABLE_PASSWORD,
    _signing_key,
    new_opaque_token,
    read_session_token,
    step_up_is_fresh,
)
from app.services import two_factor

from .conftest import ADMIN, CSRF, create_user, login, setup_admin


def _code(secret: str, offset: int = 0) -> str:
    return pyotp.TOTP(secret).at(int(time.time()) + offset * 30)


def _switch_on(client: TestClient) -> tuple[str, list[str]]:
    started = client.post("/api/v1/auth/two-factor/start", headers=CSRF)
    assert started.status_code == 200, started.text
    secret = started.json()["secret"]
    done = client.post("/api/v1/auth/two-factor/confirm", json={"code": _code(secret)}, headers=CSRF)
    assert done.status_code == 200, done.text
    return secret, done.json()["recovery_codes"]


def _sessions_of_admin() -> list[Session]:
    with db_session() as db:
        user = db.scalar(select(User).where(User.username == ADMIN["username"]))
        assert user is not None
        return list(db.scalars(select(Session).where(Session.user_id == user.id)))


def _session_id(client: TestClient) -> int:
    raw = client.cookies.get(COOKIE_NAME)
    assert raw is not None
    claims = read_session_token(raw)
    assert claims is not None
    return claims.session_id


# ---------------------------------------------------------------------------
# Storage and migration
# ---------------------------------------------------------------------------


def test_an_old_database_gets_the_step_up_column_and_existing_sessions_start_empty(tmp_path) -> None:  # noqa: ANN001
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE sessions (id INTEGER PRIMARY KEY, user_id INTEGER)"))
        connection.execute(text("INSERT INTO sessions (id, user_id) VALUES (7, 1)"))
        migrations._session_step_up_column(connection)
        migrations._session_step_up_column(connection)  # a second run changes nothing
        assert connection.execute(text("SELECT step_up_at FROM sessions WHERE id = 7")).scalar() is None
        columns = {row[1] for row in connection.execute(text("PRAGMA table_info(sessions)"))}
        assert "step_up_at" in columns


def test_a_fresh_login_has_no_step_up(client: TestClient) -> None:
    setup_admin(client)
    sessions = _sessions_of_admin()
    assert len(sessions) == 1
    assert sessions[0].step_up_at is None

    other = TestClient(client.app)
    login(other, ADMIN["username"], ADMIN["password"])
    assert all(row.step_up_at is None for row in _sessions_of_admin())


def test_the_freshness_helper_covers_five_minutes() -> None:
    now = datetime.now(UTC)
    assert step_up_is_fresh(SimpleNamespace(step_up_at=None), now) is False
    assert step_up_is_fresh(SimpleNamespace(step_up_at=now), now) is True
    assert step_up_is_fresh(SimpleNamespace(step_up_at=now - timedelta(seconds=STEP_UP_SECONDS)), now) is True
    assert step_up_is_fresh(SimpleNamespace(step_up_at=now - timedelta(seconds=STEP_UP_SECONDS + 1)), now) is False
    assert step_up_is_fresh(SimpleNamespace(step_up_at=now + timedelta(seconds=5)), now) is False


# ---------------------------------------------------------------------------
# Confirming and clearing
# ---------------------------------------------------------------------------


def test_confirming_with_the_password_returns_only_the_expiry(client: TestClient) -> None:
    setup_admin(client)
    before = datetime.now(UTC)
    answer = client.post("/api/v1/auth/step-up", json={"password": ADMIN["password"]}, headers=CSRF)
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert set(body) == {"expires_at", "seconds"}
    assert body["seconds"] == 300
    expires = datetime.fromisoformat(body["expires_at"])
    assert before + timedelta(seconds=300) <= expires <= datetime.now(UTC) + timedelta(seconds=300)
    assert "token" not in answer.text.lower()

    row = _sessions_of_admin()[0]
    assert row.step_up_at is not None
    assert step_up_is_fresh(row)
    assert not step_up_is_fresh(row, row.step_up_at + timedelta(seconds=301))


def test_confirming_with_a_second_factor_needs_the_code(client: TestClient) -> None:
    setup_admin(client)
    secret, _codes = _switch_on(client)

    missing = client.post("/api/v1/auth/step-up", json={"password": ADMIN["password"]}, headers=CSRF)
    assert missing.status_code == 401
    assert missing.json()["detail"]["code"] == "bad_code"
    assert _sessions_of_admin()[0].step_up_at is None

    wrong = client.post(
        "/api/v1/auth/step-up", json={"password": ADMIN["password"], "code": "000000"}, headers=CSRF,
    )
    assert wrong.status_code == 401
    assert wrong.json()["detail"]["code"] == "bad_code"

    done = client.post(
        "/api/v1/auth/step-up", json={"password": ADMIN["password"], "code": _code(secret, 1)}, headers=CSRF,
    )
    assert done.status_code == 200, done.text
    assert done.json()["seconds"] == STEP_UP_SECONDS
    assert _sessions_of_admin()[0].step_up_at is not None


def test_confirming_accepts_a_recovery_code_and_spends_it(client: TestClient) -> None:
    setup_admin(client)
    _secret, codes = _switch_on(client)
    answer = client.post(
        "/api/v1/auth/step-up",
        json={"password": ADMIN["password"], "recovery_code": codes[0]},
        headers=CSRF,
    )
    assert answer.status_code == 200, answer.text
    assert client.get("/api/v1/auth/two-factor").json()["recovery_codes_left"] == two_factor.CODE_COUNT - 1


def test_clearing_is_harmless_twice_and_clears_the_stamp(client: TestClient) -> None:
    setup_admin(client)
    first = client.delete("/api/v1/auth/step-up", headers=CSRF)
    assert first.status_code == 204, first.text
    assert client.post("/api/v1/auth/step-up", json={"password": ADMIN["password"]}, headers=CSRF).status_code == 200
    assert _sessions_of_admin()[0].step_up_at is not None
    second = client.delete("/api/v1/auth/step-up", headers=CSRF)
    assert second.status_code == 204
    assert _sessions_of_admin()[0].step_up_at is None
    third = client.delete("/api/v1/auth/step-up", headers=CSRF)
    assert third.status_code == 204


def test_both_methods_follow_the_app_request_header(client: TestClient) -> None:
    setup_admin(client)
    no_header = client.post("/api/v1/auth/step-up", json={"password": ADMIN["password"]})
    assert no_header.status_code == 403
    assert no_header.json()["detail"]["code"] == "csrf"
    no_delete_header = client.delete("/api/v1/auth/step-up")
    assert no_delete_header.status_code == 403
    assert no_delete_header.json()["detail"]["code"] == "csrf"


# ---------------------------------------------------------------------------
# Refusals and throttling
# ---------------------------------------------------------------------------


def test_a_wrong_password_is_refused_and_throttled(client: TestClient) -> None:
    setup_admin(client)
    first = client.post("/api/v1/auth/step-up", json={"password": "definitely-wrong"}, headers=CSRF)
    assert first.status_code == 401
    assert first.json()["detail"]["code"] == "bad_credentials"
    assert _sessions_of_admin()[0].step_up_at is None

    codes = [
        client.post("/api/v1/auth/step-up", json={"password": "definitely-wrong"}, headers=CSRF).status_code
        for _ in range(10)
    ]
    assert codes[0] == 401
    assert codes[-1] == 429


def test_wrong_codes_are_throttled_like_the_second_step(client: TestClient) -> None:
    setup_admin(client)
    _switch_on(client)
    codes = [
        client.post(
            "/api/v1/auth/step-up", json={"password": ADMIN["password"], "code": "000000"}, headers=CSRF,
        ).status_code
        for _ in range(6)
    ]
    assert codes[:5] == [401] * 5
    assert codes[-1] == 429
    assert _sessions_of_admin()[0].step_up_at is None


def test_a_wrong_password_and_a_wrong_code_look_like_login_does(client: TestClient) -> None:
    setup_admin(client)
    _switch_on(client)
    wrong_password = client.post("/api/v1/auth/step-up", json={"password": "nope-nope-nope"}, headers=CSRF)
    assert wrong_password.status_code == 401
    assert wrong_password.json()["detail"] == {
        "code": "bad_credentials", "message": "User name or password is wrong.",
    }
    wrong_code = client.post(
        "/api/v1/auth/step-up", json={"password": ADMIN["password"], "code": "000000"}, headers=CSRF,
    )
    assert wrong_code.status_code == 401
    assert wrong_code.json()["detail"] == {"code": "bad_code", "message": "That code is not right."}


def test_a_disabled_user_is_refused(client: TestClient) -> None:
    setup_admin(client)
    user = create_user(client, "sam")
    other = TestClient(client.app)
    login(other, "sam", "another-long-password")
    assert client.patch(f"/api/v1/users/{user['id']}", json={"disabled": True}, headers=CSRF).status_code == 200
    refused = other.post("/api/v1/auth/step-up", json={"password": "another-long-password"}, headers=CSRF)
    assert refused.status_code == 401
    assert refused.json()["detail"]["code"] == "unauthenticated"


def test_a_revoked_session_is_refused(client: TestClient) -> None:
    setup_admin(client)
    other = TestClient(client.app)
    login(other, ADMIN["username"], ADMIN["password"])
    other_session = _session_id(other)
    assert client.delete(f"/api/v1/auth/sessions/{other_session}", headers=CSRF).status_code == 204
    refused = other.post("/api/v1/auth/step-up", json={"password": ADMIN["password"]}, headers=CSRF)
    assert refused.status_code == 401
    assert refused.json()["detail"]["code"] == "unauthenticated"


def test_an_expired_session_cookie_is_refused(client: TestClient) -> None:
    admin = setup_admin(client)
    session_id = _session_id(client)
    now = datetime.now(UTC)
    expired = jwt.encode(
        {
            "sub": str(admin["id"]),
            "sid": session_id,
            "iat": int(now.timestamp()),
            "ms": int(now.timestamp() * 1000),
            "exp": int(now.timestamp()) - 10,
        },
        _signing_key(),
        algorithm=ALGORITHM,
    )
    old = TestClient(client.app)
    old.cookies.set(COOKIE_NAME, expired)
    refused = old.post("/api/v1/auth/step-up", json={"password": ADMIN["password"]}, headers=CSRF)
    assert refused.status_code == 401
    assert refused.json()["detail"]["code"] == "unauthenticated"


def test_a_passwordless_home_session_is_refused(client: TestClient) -> None:
    setup_admin(client)
    kitchen = create_user(client, "kitchen")
    answer = client.put(
        "/api/v1/settings/home-network",
        json={"enabled": True, "networks": ["192.168.1.0/24"], "user_id": kitchen["id"]},
        headers=CSRF,
    )
    assert answer.status_code == 200, answer.text
    tablet = TestClient(client.app, client=("192.168.1.20", 50000))
    signed = tablet.post("/api/v1/auth/home", json={}, headers=CSRF)
    assert signed.status_code == 200, signed.text
    refused = tablet.post(
        "/api/v1/auth/step-up", json={"password": "another-long-password"}, headers=CSRF,
    )
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "home_session"
    with db_session() as db:
        home_rows = list(db.scalars(select(Session).where(Session.user_id == kitchen["id"])))
    assert home_rows and all(row.step_up_at is None for row in home_rows)


def test_an_api_token_is_refused(client: TestClient) -> None:
    setup_admin(client)
    token = client.post("/api/v1/tokens", json={"name": "script", "scope": "full"}, headers=CSRF).json()["token"]
    bare = TestClient(client.app)
    refused = bare.post(
        "/api/v1/auth/step-up",
        json={"password": ADMIN["password"]},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "session_required"


def test_a_kiosk_is_refused(client: TestClient) -> None:
    setup_admin(client)
    board = client.post("/api/v1/boards", json={"name": "Hall"}, headers=CSRF).json()
    made = client.post(f"/api/v1/boards/{board['slug']}/kiosk-tokens", json={"name": "Hall"}, headers=CSRF)
    assert made.status_code == 201, made.text
    display = TestClient(client.app)
    assert display.post("/api/v1/kiosk/session", json={"token": made.json()["token"]}, headers=CSRF).status_code == 200
    refused = display.post("/api/v1/auth/step-up", json={"password": ADMIN["password"]}, headers=CSRF)
    assert refused.status_code == 401
    assert refused.json()["detail"]["code"] == "unauthenticated"


def test_an_account_without_a_password_is_refused(client: TestClient) -> None:
    setup_admin(client)
    create_user(client, "provider-only")
    other = TestClient(client.app)
    login(other, "provider-only", "another-long-password")
    with db_session() as db:
        person = db.scalar(select(User).where(User.username == "provider-only"))
        assert person is not None
        person.password_hash = UNUSABLE_PASSWORD
        db.commit()
    refused = other.post("/api/v1/auth/step-up", json={"password": "anything-at-all"}, headers=CSRF)
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "no_password"


def test_a_signed_out_caller_is_refused(client: TestClient) -> None:
    fresh = TestClient(client.app)
    assert fresh.post("/api/v1/auth/step-up", json={"password": ADMIN["password"]}, headers=CSRF).status_code == 401
    assert fresh.delete("/api/v1/auth/step-up", headers=CSRF).status_code == 401


# ---------------------------------------------------------------------------
# Credential changes and sign-out end an old confirmation
# ---------------------------------------------------------------------------


def test_signing_out_clears_the_confirmation(client: TestClient) -> None:
    setup_admin(client)
    session_id = _session_id(client)
    assert client.post("/api/v1/auth/step-up", json={"password": ADMIN["password"]}, headers=CSRF).status_code == 200
    assert client.post("/api/v1/auth/logout", headers=CSRF).status_code == 204
    with db_session() as db:
        row = db.get(Session, session_id)
        assert row is not None and row.revoked is True and row.step_up_at is None


def test_revoking_another_session_clears_its_confirmation(client: TestClient) -> None:
    setup_admin(client)
    other = TestClient(client.app)
    login(other, ADMIN["username"], ADMIN["password"])
    other_session = _session_id(other)
    assert other.post("/api/v1/auth/step-up", json={"password": ADMIN["password"]}, headers=CSRF).status_code == 200
    assert client.delete(f"/api/v1/auth/sessions/{other_session}", headers=CSRF).status_code == 204
    with db_session() as db:
        row = db.get(Session, other_session)
        assert row is not None and row.revoked is True and row.step_up_at is None


def test_a_password_change_clears_every_session_of_the_account(client: TestClient) -> None:
    setup_admin(client)
    other = TestClient(client.app)
    login(other, ADMIN["username"], ADMIN["password"])
    assert client.post("/api/v1/auth/step-up", json={"password": ADMIN["password"]}, headers=CSRF).status_code == 200
    assert other.post("/api/v1/auth/step-up", json={"password": ADMIN["password"]}, headers=CSRF).status_code == 200
    assert all(row.step_up_at is not None for row in _sessions_of_admin())

    changed = client.post(
        "/api/v1/auth/password",
        json={"current_password": ADMIN["password"], "new_password": "a-brand-new-long-one"},
        headers=CSRF,
    )
    assert changed.status_code == 204, changed.text
    rows = _sessions_of_admin()
    assert len(rows) >= 2
    assert all(row.step_up_at is None for row in rows)


def test_a_password_reset_clears_every_session_of_the_account(client: TestClient) -> None:
    setup_admin(client)
    other = TestClient(client.app)
    login(other, ADMIN["username"], ADMIN["password"])
    assert client.post("/api/v1/auth/step-up", json={"password": ADMIN["password"]}, headers=CSRF).status_code == 200
    with db_session() as db:
        user = db.scalar(select(User).where(User.username == ADMIN["username"]))
        assert user is not None
        token, token_hash, _prefix = new_opaque_token("nr")
        db.add(PasswordReset(
            user_id=user.id, token_hash=token_hash,
            expires_at=utcnow() + timedelta(minutes=30),
        ))
        db.commit()
    reset = client.post("/api/v1/auth/reset", json={"token": token, "new_password": "a-brand-new-long-one"})
    assert reset.status_code == 204, reset.text
    rows = _sessions_of_admin()
    assert rows and all(row.revoked is True and row.step_up_at is None for row in rows)


def test_no_password_or_code_is_written_to_the_log_or_the_answer(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    setup_admin(client)
    secret, _codes = _switch_on(client)
    caplog.set_level(logging.INFO, logger="nexdeck.auth")
    wrong_password = "super-secret-password-xyz"
    refused = client.post("/api/v1/auth/step-up", json={"password": wrong_password}, headers=CSRF)
    assert refused.status_code == 401
    assert wrong_password not in refused.text
    assert wrong_password not in caplog.text

    caplog.clear()
    code = _code(secret, 1)
    done = client.post("/api/v1/auth/step-up", json={"password": ADMIN["password"], "code": code}, headers=CSRF)
    assert done.status_code == 200, done.text
    assert ADMIN["password"] not in done.text and code not in done.text
    assert ADMIN["password"] not in caplog.text and code not in caplog.text
