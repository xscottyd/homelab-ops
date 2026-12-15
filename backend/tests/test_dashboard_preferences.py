"""Per-account dashboard layout and navigation preferences."""

from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.db import db_session
from app.migrations import schema_version
from app.models import DashboardPreference

from .conftest import CSRF, create_user, login, setup_admin
from .test_groups import _board


def _pages(client: TestClient, name: str = "Home") -> tuple[dict, list[int]]:
    board = _board(client, name)
    for page_name in ("Compute", "Storage"):
        answer = client.post(
            f"/api/v1/boards/{board['slug']}/pages",
            json={"name": page_name},
            headers=CSRF,
        )
        assert answer.status_code == 201, answer.text
    pages = client.get(f"/api/v1/boards/{board['slug']}").json()["pages"]
    return board, [page["id"] for page in pages]


def _body(ids: list[int], **changes: object) -> dict:
    return {
        "overview_layout": "signal",
        "page_order": ids,
        "hidden_pages": [],
        "landing_page_id": ids[0],
        **changes,
    }


def test_defaults_follow_global_page_order_without_creating_a_row(client: TestClient) -> None:
    setup_admin(client)
    board, ids = _pages(client)
    answer = client.get(f"/api/v1/boards/{board['slug']}/preferences")
    assert answer.status_code == 200, answer.text
    assert answer.json() == _body(ids)
    with db_session() as db:
        assert db.scalar(select(func.count()).select_from(DashboardPreference)) == 0


def test_preferences_persist_without_moving_global_pages(client: TestClient) -> None:
    setup_admin(client)
    board, ids = _pages(client)
    before = client.get(f"/api/v1/boards/{board['slug']}").json()["pages"]
    wanted = _body(
        list(reversed(ids)),
        overview_layout="focus",
        hidden_pages=[ids[0]],
        landing_page_id=ids[1],
    )
    answer = client.put(f"/api/v1/boards/{board['slug']}/preferences", json=wanted, headers=CSRF)
    assert answer.status_code == 200, answer.text
    assert answer.json() == wanted
    assert client.get(f"/api/v1/boards/{board['slug']}/preferences").json() == wanted
    assert client.get(f"/api/v1/boards/{board['slug']}").json()["pages"] == before


def test_page_order_hidden_pages_and_landing_are_validated(client: TestClient) -> None:
    setup_admin(client)
    board, ids = _pages(client)
    _other, foreign = _pages(client, "Other")
    bad_bodies = [
        _body(ids[:2]),
        _body([*ids, ids[0]]),
        _body([*ids[:2], foreign[0]]),
        _body(ids, hidden_pages=[ids[0], ids[0]]),
        _body(ids, hidden_pages=[foreign[0]]),
        _body(ids, hidden_pages=ids),
        _body(ids, landing_page_id=foreign[0]),
        _body(ids, overview_layout="invented"),
        {**_body(ids), "invented": True},
    ]
    for body in bad_bodies:
        answer = client.put(f"/api/v1/boards/{board['slug']}/preferences", json=body, headers=CSRF)
        assert answer.status_code in (400, 422), (body, answer.text)
    assert client.get(f"/api/v1/boards/{board['slug']}/preferences").json() == _body(ids)


def test_a_hidden_landing_page_falls_back_to_the_first_visible_page(client: TestClient) -> None:
    setup_admin(client)
    board, ids = _pages(client)
    answer = client.put(
        f"/api/v1/boards/{board['slug']}/preferences",
        json=_body(ids, hidden_pages=[ids[0]], landing_page_id=ids[0]),
        headers=CSRF,
    )
    assert answer.status_code == 200, answer.text
    assert answer.json() == _body(ids, hidden_pages=[ids[0]], landing_page_id=ids[1])


def test_a_viewer_has_private_preferences_without_edit_permission(client: TestClient) -> None:
    setup_admin(client)
    board, ids = _pages(client)
    viewer = create_user(client, "viewer")
    answer = client.put(
        f"/api/v1/boards/{board['slug']}/shares",
        json={"shares": [{"user_id": viewer["id"], "level": "view"}]},
        headers=CSRF,
    )
    assert answer.status_code == 200, answer.text

    login(client, "viewer", "another-long-password")
    wanted = _body(
        [ids[1], ids[2], ids[0]],
        overview_layout="topology",
        hidden_pages=[ids[0]],
        landing_page_id=ids[1],
    )
    answer = client.put(f"/api/v1/boards/{board['slug']}/preferences", json=wanted, headers=CSRF)
    assert answer.status_code == 200, answer.text
    assert answer.json() == wanted

    login(client, "admin", "correct-horse-battery")
    assert client.get(f"/api/v1/boards/{board['slug']}/preferences").json() == _body(ids)


def test_an_unrelated_account_cannot_read_or_write_preferences(client: TestClient) -> None:
    setup_admin(client)
    board, ids = _pages(client)
    create_user(client, "outsider")
    login(client, "outsider", "another-long-password")
    assert client.get(f"/api/v1/boards/{board['slug']}/preferences").status_code == 403
    answer = client.put(f"/api/v1/boards/{board['slug']}/preferences", json=_body(ids), headers=CSRF)
    assert answer.status_code == 403


def test_deleted_and_new_pages_leave_a_safe_normalised_view(client: TestClient) -> None:
    setup_admin(client)
    board, ids = _pages(client)
    wanted = _body(ids, hidden_pages=[ids[2]], landing_page_id=ids[1])
    assert client.put(f"/api/v1/boards/{board['slug']}/preferences", json=wanted, headers=CSRF).status_code == 200
    assert client.delete(f"/api/v1/pages/{ids[1]}", headers=CSRF).status_code == 200
    answer = client.post(
        f"/api/v1/boards/{board['slug']}/pages",
        json={"name": "Network"},
        headers=CSRF,
    )
    assert answer.status_code == 201, answer.text
    new_id = next(page["id"] for page in answer.json()["pages"] if page["name"] == "Network")

    current = client.get(f"/api/v1/boards/{board['slug']}/preferences").json()
    assert current["page_order"] == [ids[0], ids[2], new_id]
    assert current["hidden_pages"] == [ids[2]]
    assert current["landing_page_id"] == ids[0]


def test_deleting_a_board_removes_its_preferences(client: TestClient) -> None:
    setup_admin(client)
    board, ids = _pages(client)
    assert client.put(f"/api/v1/boards/{board['slug']}/preferences", json=_body(ids), headers=CSRF).status_code == 200
    assert client.delete(f"/api/v1/boards/{board['slug']}", headers=CSRF).status_code == 204
    with db_session() as db:
        assert db.scalar(select(func.count()).select_from(DashboardPreference)) == 0


def test_fresh_database_is_at_the_dashboard_preference_schema_version(client: TestClient) -> None:
    setup_admin(client)
    assert schema_version() >= 34
