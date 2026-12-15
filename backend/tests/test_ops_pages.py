"""The homelab Overview page kind, its defaults and board-file round trips."""

from __future__ import annotations

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db import db_session
from app.models import Page, User
from app.services import templates

from .conftest import CSRF, setup_admin
from .test_groups import _board

EXPECTED = ["Overview", "Compute", "Services", "Storage", "Network", "Cameras", "Alerts"]


def _starter(client: TestClient) -> dict:
    summary = client.get("/api/v1/boards").json()[0]
    return client.get(f"/api/v1/boards/{summary['slug']}").json()


def test_first_start_has_seven_real_pages(client: TestClient) -> None:
    setup_admin(client)
    board = _starter(client)
    assert [page["name"] for page in board["pages"]] == EXPECTED
    assert [page["slug"] for page in board["pages"]] == [name.lower() for name in EXPECTED]
    assert board["pages"][0]["kind"] == "ops"
    assert all(page["kind"] == "cards" for page in board["pages"][1:])
    assert all(page["widgets"] == [] for page in board["pages"][1:])


def test_ops_pages_survive_yaml_export_and_import(client: TestClient) -> None:
    setup_admin(client)
    board = _starter(client)
    exported = client.get(f"/api/v1/boards/{board['slug']}/export")
    assert exported.status_code == 200, exported.text
    document = yaml.safe_load(exported.text)
    assert [page["name"] for page in document["pages"]] == EXPECTED
    assert document["pages"][0]["kind"] == "ops"

    imported = client.post("/api/v1/boards/import", json={"yaml_text": exported.text, "slug": "copy"}, headers=CSRF)
    assert imported.status_code == 201, imported.text
    pages = imported.json()["pages"]
    assert [page["name"] for page in pages] == EXPECTED
    assert pages[0]["kind"] == "ops"


def test_template_install_preserves_kind_and_empty_pages(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    setup_admin(client)
    document = {
        "template": {"id": "ops-test", "name": "Ops test", "description": "", "icon": "layout-dashboard", "settings": {}, "slots": []},
        "pages": [{"name": name, "kind": "ops" if name == "Overview" else "cards", "cards": []} for name in EXPECTED],
    }
    monkeypatch.setattr(templates, "get", lambda template_id: document)
    with db_session() as db:
        user = db.scalar(select(User).where(User.username == "admin"))
        assert user is not None
        board = templates.install(db, "ops-test", user=user, name="Ops test", slots={}, texts={})
        rows = db.scalars(select(Page).where(Page.board_id == board.id).order_by(Page.position)).all()
        assert [row.name for row in rows] == EXPECTED
        assert [row.kind for row in rows] == ["ops", *(["cards"] * 6)]


def test_demo_overview_uses_ops_regions(client: TestClient) -> None:
    setup_admin(client, demo=True)
    board = _starter(client)
    overview = board["pages"][0]
    assert overview["kind"] == "ops"
    assert len(overview["widgets"]) > 10
    assert all(widget["options"].get("ops_slot") in {"attention", "kpis", "activity", "network", "spotlight", "systems", "map"} for widget in overview["widgets"])


def test_overview_region_is_checked(client: TestClient) -> None:
    setup_admin(client)
    board = _board(client, "Lab")
    page_id = board["pages"][0]["id"]
    bad = client.post(
        f"/api/v1/pages/{page_id}/widgets",
        json={"kind": "core.clock", "options": {"ops_slot": "invented"}},
        headers=CSRF,
    )
    assert bad.status_code == 400, bad.text
    assert bad.json()["detail"]["code"] == "bad_ops_slot"
    good = client.post(
        f"/api/v1/pages/{page_id}/widgets",
        json={"kind": "core.clock", "options": {"ops_slot": "network"}},
        headers=CSRF,
    )
    assert good.status_code == 201, good.text
    assert good.json()["widget"]["options"]["ops_slot"] == "network"


def test_an_ordinary_new_board_keeps_upstream_defaults(client: TestClient) -> None:
    setup_admin(client)
    board = _board(client, "Lab")
    assert len(board["pages"]) == 1
    assert board["pages"][0]["kind"] == "cards"
