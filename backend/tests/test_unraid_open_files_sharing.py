"""The Unraid open-files sharing guard: both directions for every entry path."""

from __future__ import annotations

import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db import db_session
from app.models import BoardShare, KioskToken, Page, Widget

from .conftest import CSRF, create_user, setup_admin

OPEN_FILES = "unraid.open_files"


def _board(client: TestClient, name: str) -> dict:
    answer = client.post("/api/v1/boards", json={"name": name}, headers=CSRF)
    assert answer.status_code == 201, answer.text
    return answer.json()


def _page(client: TestClient, slug: str, name: str) -> dict:
    answer = client.post(f"/api/v1/boards/{slug}/pages", json={"name": name}, headers=CSRF)
    assert answer.status_code == 201, answer.text
    return next(page for page in answer.json()["pages"] if page["name"] == name)


def _widget(client: TestClient, page_id: int, kind: str = OPEN_FILES, **extra: object) -> dict:
    answer = client.post(f"/api/v1/pages/{page_id}/widgets", json={"kind": kind, **extra}, headers=CSRF)
    assert answer.status_code == 201, answer.text
    return answer.json()["widget"]


def _share(client: TestClient, slug: str, user_id: int):
    return client.put(
        f"/api/v1/boards/{slug}/shares",
        json={"shares": [{"user_id": user_id, "level": "view"}]},
        headers=CSRF,
    )


def _share_board(client: TestClient, board: dict) -> dict:
    user = create_user(client, f"viewer{board['id']}")
    answer = _share(client, board["slug"], user["id"])
    assert answer.status_code == 200, answer.text
    return user


def _kiosk(client: TestClient, slug: str) -> dict:
    answer = client.post(f"/api/v1/boards/{slug}/kiosk-tokens", json={"name": "Wall"}, headers=CSRF)
    assert answer.status_code == 201, answer.text
    return answer.json()


def _revoke_kiosk(client: TestClient, token_id: int) -> None:
    answer = client.delete(f"/api/v1/kiosk-tokens/{token_id}", headers=CSRF)
    assert answer.status_code == 204, answer.text


def _assert_refused(answer) -> None:
    assert answer.status_code == 409, answer.text
    detail = answer.json()["detail"]
    assert detail["code"] == "sensitive_widget_shared"
    assert "unraid.open_files" in detail["message"]


def _board_widgets(board_id: int) -> list[Widget]:
    with db_session() as db:
        return list(db.scalars(select(Widget).join(Page).where(Page.board_id == board_id).order_by(Widget.id)))


def _add_share_row(board_id: int, user_id: int) -> None:
    """Simulate a board shared before the guard existed (legacy database state)."""
    with db_session() as db:
        db.add(BoardShare(board_id=board_id, user_id=user_id, role=None, level="view"))
        db.commit()


def _add_kiosk_row(board_id: int) -> None:
    """Simulate a live kiosk link on a board that already holds open_files."""
    with db_session() as db:
        db.add(KioskToken(
            board_id=board_id, name="Legacy wall", token_hash=f"legacy-{board_id}",
            prefix="nk_legacy", allow_actions=False,
        ))
        db.commit()


def _export(client: TestClient, slug: str) -> dict:
    answer = client.get(f"/api/v1/boards/{slug}/export?ids=true")
    assert answer.status_code == 200, answer.text
    return yaml.safe_load(answer.text)


def _save(client: TestClient, slug: str, document: dict):
    return client.put(
        f"/api/v1/boards/{slug}/yaml",
        json={"yaml_text": yaml.safe_dump(document, sort_keys=False)},
        headers=CSRF,
    )


def test_create_is_allowed_when_unshared_and_refused_when_shared_or_kiosk(client: TestClient) -> None:
    setup_admin(client)
    private = _board(client, "Private")
    made = _widget(client, private["pages"][0]["id"], OPEN_FILES)
    assert made["kind"] == OPEN_FILES

    shared = _board(client, "Shared")
    _share_board(client, shared)
    _assert_refused(client.post(
        f"/api/v1/pages/{shared['pages'][0]['id']}/widgets",
        json={"kind": OPEN_FILES}, headers=CSRF,
    ))
    assert _board_widgets(shared["id"]) == []

    kiosk = _board(client, "Wall")
    _kiosk(client, kiosk["slug"])
    _assert_refused(client.post(
        f"/api/v1/pages/{kiosk['pages'][0]['id']}/widgets",
        json={"kind": OPEN_FILES}, headers=CSRF,
    ))
    assert _board_widgets(kiosk["id"]) == []

    ordinary = client.post(
        f"/api/v1/pages/{shared['pages'][0]['id']}/widgets",
        json={"kind": "core.clock"}, headers=CSRF,
    )
    assert ordinary.status_code == 201, "the guard is specific to sensitive widget kinds"


def test_patch_is_allowed_when_unshared_and_refused_on_shared_or_kiosk_board(client: TestClient) -> None:
    setup_admin(client)
    private = _board(client, "Private")
    widget = _widget(client, private["pages"][0]["id"], OPEN_FILES)
    allowed = client.patch(f"/api/v1/widgets/{widget['id']}", json={"title": "Owner files"}, headers=CSRF)
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["title"] == "Owner files"

    legacy_shared = _board(client, "Legacy shared")
    shared_widget = _widget(client, legacy_shared["pages"][0]["id"], OPEN_FILES)
    viewer = create_user(client, "legacyviewer")
    _add_share_row(legacy_shared["id"], viewer["id"])
    _assert_refused(client.patch(
        f"/api/v1/widgets/{shared_widget['id']}", json={"title": "Changed"}, headers=CSRF,
    ))
    assert _board_widgets(legacy_shared["id"])[0].title == shared_widget["title"]

    legacy_kiosk = _board(client, "Legacy kiosk")
    kiosk_widget = _widget(client, legacy_kiosk["pages"][0]["id"], OPEN_FILES)
    _add_kiosk_row(legacy_kiosk["id"])
    _assert_refused(client.patch(
        f"/api/v1/widgets/{kiosk_widget['id']}", json={"title": "Changed"}, headers=CSRF,
    ))
    assert _board_widgets(legacy_kiosk["id"])[0].title == kiosk_widget["title"]


def test_same_board_move_of_open_files_is_refused_on_a_shared_board(client: TestClient) -> None:
    setup_admin(client)
    board = _board(client, "Shared")
    second = _page(client, board["slug"], "Second")
    widget = _widget(client, board["pages"][0]["id"], OPEN_FILES)
    viewer = create_user(client, "moverviewer")
    _add_share_row(board["id"], viewer["id"])

    _assert_refused(client.post(
        "/api/v1/widgets/move",
        json={"ids": [widget["id"]], "page_id": second["id"]},
        headers=CSRF,
    ))
    rows = _board_widgets(board["id"])
    assert [(row.id, row.page_id) for row in rows] == [(widget["id"], board["pages"][0]["id"])]


def test_cross_board_move_to_a_shared_or_kiosk_board_is_refused_and_source_is_unchanged(client: TestClient) -> None:
    setup_admin(client)
    source = _board(client, "Source")
    widget = _widget(client, source["pages"][0]["id"], OPEN_FILES)

    shared = _board(client, "Shared destination")
    _share_board(client, shared)
    _assert_refused(client.post(
        "/api/v1/widgets/move",
        json={"ids": [widget["id"]], "page_id": shared["pages"][0]["id"]},
        headers=CSRF,
    ))
    assert [(row.id, row.page_id) for row in _board_widgets(source["id"])] == [(widget["id"], source["pages"][0]["id"])]
    assert _board_widgets(shared["id"]) == []

    kiosk = _board(client, "Kiosk destination")
    _kiosk(client, kiosk["slug"])
    _assert_refused(client.post(
        "/api/v1/widgets/move",
        json={"ids": [widget["id"]], "page_id": kiosk["pages"][0]["id"]},
        headers=CSRF,
    ))
    assert [(row.id, row.page_id) for row in _board_widgets(source["id"])] == [(widget["id"], source["pages"][0]["id"])]
    assert _board_widgets(kiosk["id"]) == []


def test_cross_board_copy_to_a_shared_or_kiosk_board_is_refused(client: TestClient) -> None:
    setup_admin(client)
    source = _board(client, "Source")
    widget = _widget(client, source["pages"][0]["id"], OPEN_FILES)

    shared = _board(client, "Shared destination")
    _share_board(client, shared)
    _assert_refused(client.post(
        "/api/v1/widgets/copy",
        json={"ids": [widget["id"]], "page_id": shared["pages"][0]["id"]},
        headers=CSRF,
    ))
    assert _board_widgets(shared["id"]) == []
    assert [row.id for row in _board_widgets(source["id"])] == [widget["id"]]

    kiosk = _board(client, "Kiosk destination")
    _kiosk(client, kiosk["slug"])
    _assert_refused(client.post(
        "/api/v1/widgets/copy",
        json={"ids": [widget["id"]], "page_id": kiosk["pages"][0]["id"]},
        headers=CSRF,
    ))
    assert _board_widgets(kiosk["id"]) == []


def test_same_board_copy_on_a_shared_board_is_refused(client: TestClient) -> None:
    setup_admin(client)
    board = _board(client, "Shared")
    second = _page(client, board["slug"], "Second")
    widget = _widget(client, board["pages"][0]["id"], OPEN_FILES)
    viewer = create_user(client, "copyviewer")
    _add_share_row(board["id"], viewer["id"])

    _assert_refused(client.post(
        "/api/v1/widgets/copy",
        json={"ids": [widget["id"]], "page_id": second["id"]},
        headers=CSRF,
    ))
    assert [row.id for row in _board_widgets(board["id"])] == [widget["id"]]
    with db_session() as db:
        page = db.get(Page, second["id"])
        assert page is not None and page.widgets == []


def test_yaml_edit_adding_open_files_to_a_shared_board_is_refused_before_changing_rows(client: TestClient) -> None:
    setup_admin(client)
    board = _board(client, "Shared")
    note = _widget(client, board["pages"][0]["id"], "core.markdown", title="Notes", options={"content": "old"})
    viewer = _share_board(client, board)
    before_document = _export(client, board["slug"])
    before_shares = client.get(f"/api/v1/boards/{board['slug']}/shares").json()

    document = _export(client, board["slug"])
    document["board"]["name"] = "Renamed by refused edit"
    document["pages"][0]["widgets"].append({"kind": OPEN_FILES, "title": "Sensitive"})
    document["pages"][0]["widgets"] = [card for card in document["pages"][0]["widgets"] if card.get("id") != note["id"]]

    _assert_refused(_save(client, board["slug"], document))

    after = client.get(f"/api/v1/boards/{board['slug']}").json()
    assert after["name"] == board["name"]
    assert [(row.id, row.kind, row.title) for row in _board_widgets(board["id"])] == [(note["id"], "core.markdown", "Notes")]
    assert client.get(f"/api/v1/boards/{board['slug']}/shares").json() == before_shares
    assert before_shares and before_shares[0]["user_id"] == viewer["id"]
    assert _export(client, board["slug"])["pages"][0]["widgets"][0]["id"] == before_document["pages"][0]["widgets"][0]["id"]


def test_yaml_edit_adding_open_files_to_a_kiosk_board_is_refused(client: TestClient) -> None:
    setup_admin(client)
    board = _board(client, "Kiosk")
    _widget(client, board["pages"][0]["id"], "core.markdown", title="Notes")
    token = _kiosk(client, board["slug"])
    document = _export(client, board["slug"])
    document["pages"][0]["widgets"].append({"kind": OPEN_FILES, "title": "Sensitive"})

    _assert_refused(_save(client, board["slug"], document))

    assert [row.kind for row in _board_widgets(board["id"])] == ["core.markdown"]
    tokens = client.get(f"/api/v1/boards/{board['slug']}/kiosk-tokens").json()
    assert [row["id"] for row in tokens] == [token["id"]]


def test_sharing_and_kiosk_creation_are_refused_while_open_files_is_on_the_board(client: TestClient) -> None:
    setup_admin(client)
    board = _board(client, "Private")
    widget = _widget(client, board["pages"][0]["id"], OPEN_FILES)
    viewer = create_user(client, "blockedviewer")

    _assert_refused(_share(client, board["slug"], viewer["id"]))
    assert client.get(f"/api/v1/boards/{board['slug']}/shares").json() == []
    _assert_refused(client.post(
        f"/api/v1/boards/{board['slug']}/kiosk-tokens", json={"name": "Wall"}, headers=CSRF,
    ))
    assert client.get(f"/api/v1/boards/{board['slug']}/kiosk-tokens").json() == []
    assert [row.id for row in _board_widgets(board["id"])] == [widget["id"]]


def test_a_revoked_kiosk_allows_open_files_but_new_links_and_shares_stay_refused(client: TestClient) -> None:
    setup_admin(client)
    board = _board(client, "Formerly wall")
    token = _kiosk(client, board["slug"])
    _revoke_kiosk(client, token["id"])

    widget = _widget(client, board["pages"][0]["id"], OPEN_FILES)
    assert widget["kind"] == OPEN_FILES

    _assert_refused(client.post(
        f"/api/v1/boards/{board['slug']}/kiosk-tokens", json={"name": "Wall again"}, headers=CSRF,
    ))
    assert client.get(f"/api/v1/boards/{board['slug']}/kiosk-tokens").json() == []
    viewer = create_user(client, "revokedviewer")
    _assert_refused(_share(client, board["slug"], viewer["id"]))
    assert client.get(f"/api/v1/boards/{board['slug']}/shares").json() == []
    with db_session() as db:
        rows = list(db.scalars(select(KioskToken).where(KioskToken.board_id == board["id"])))
        assert [(row.id, row.revoked) for row in rows] == [(token["id"], True)]


def test_unshared_owner_can_create_patch_move_copy_and_edit_yaml_with_open_files(client: TestClient) -> None:
    setup_admin(client)
    source = _board(client, "Source")
    second = _page(client, source["slug"], "Second")
    widget = _widget(client, source["pages"][0]["id"], OPEN_FILES)

    patched = client.patch(f"/api/v1/widgets/{widget['id']}", json={"title": "Mine"}, headers=CSRF)
    assert patched.status_code == 200, patched.text

    moved = client.post(
        "/api/v1/widgets/move", json={"ids": [widget["id"]], "page_id": second["id"]}, headers=CSRF,
    )
    assert moved.status_code == 200, moved.text
    assert _board_widgets(source["id"])[0].page_id == second["id"]

    destination = _board(client, "Destination")
    moved_across = client.post(
        "/api/v1/widgets/move",
        json={"ids": [widget["id"]], "page_id": destination["pages"][0]["id"]},
        headers=CSRF,
    )
    assert moved_across.status_code == 200, moved_across.text
    assert [(row.id, row.page_id) for row in _board_widgets(destination["id"])] == [
        (widget["id"], destination["pages"][0]["id"]),
    ]

    copied = client.post(
        "/api/v1/widgets/copy",
        json={"ids": [widget["id"]], "page_id": source["pages"][0]["id"]},
        headers=CSRF,
    )
    assert copied.status_code == 200, copied.text
    assert copied.json()["copied"] == 1
    assert len(_board_widgets(source["id"])) == 1 and len(_board_widgets(destination["id"])) == 1

    document = _export(client, source["slug"])
    document["pages"][0]["widgets"].append({"kind": OPEN_FILES, "title": "From YAML"})
    saved = _save(client, source["slug"], document)
    assert saved.status_code == 200, saved.text
    saved_rows = _board_widgets(source["id"])
    assert len(saved_rows) == 2 and all(row.kind == OPEN_FILES for row in saved_rows)
    assert any(row.title == "From YAML" for row in saved_rows)


def test_importing_yaml_with_open_files_creates_a_new_unshared_board(client: TestClient) -> None:
    setup_admin(client)
    document = {
        "nexdeck": 1,
        "board": {"name": "Imported private"},
        "pages": [{
            "name": "Overview",
            "widgets": [{"kind": OPEN_FILES, "title": "Imported files"}],
        }],
    }
    answer = client.post(
        "/api/v1/boards/import",
        json={"yaml_text": yaml.safe_dump(document, sort_keys=False)},
        headers=CSRF,
    )
    assert answer.status_code == 201, answer.text
    view = answer.json()
    assert [widget["kind"] for page in view["pages"] for widget in page["widgets"]] == [OPEN_FILES]
    assert client.get(f"/api/v1/boards/{view['slug']}/shares").json() == []
    assert client.get(f"/api/v1/boards/{view['slug']}/kiosk-tokens").json() == []

    viewer = create_user(client, "importviewer")
    _assert_refused(_share(client, view["slug"], viewer["id"]))
