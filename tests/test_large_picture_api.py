from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from oversight.api.people import person_id
from oversight.config import ProcessConfig
from oversight.demo import seed_demo
from oversight.derive.run import run_derive
from oversight.ingest.avatars import version_of
from oversight.store.db import Store
from tests.test_api_overview import NOW, make_client, make_settings

PNG_LARGE = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x01" * 64


@pytest.fixture(scope="module")
def picture(tmp_path_factory: pytest.TempPathFactory) -> tuple[TestClient, str, str]:
    """The demo board with one person's bigger picture stored, and another with none."""
    settings = make_settings(tmp_path_factory.mktemp("large_picture"))
    store = Store.open(settings.db_file)
    try:
        seed_demo(store, now=NOW, seed=20261104)
        run_derive(store, ProcessConfig.load(settings.process_file), projects=["DEMO"], now=lambda: NOW)
        first, second = (row[0] for row in store.query(
            "SELECT DISTINCT assignee_id FROM issues WHERE project_key = 'DEMO' AND assignee_id IS NOT NULL"
            " ORDER BY assignee_id LIMIT 2"))
        with store.transaction():
            store.conn.execute("UPDATE people SET avatar_large = ?, avatar_large_type = 'image/png',"
                               " avatar_large_hash = ? WHERE account_id = ?", (PNG_LARGE, version_of(PNG_LARGE), first))
    finally:
        store.close()
    return make_client(settings, NOW), person_id(first), person_id(second)


def test_the_bigger_picture_is_served_on_size_large_and_named_on_the_card(picture: tuple[TestClient, str, str]) -> None:
    client, with_large, _without = picture
    response = client.get(f"/api/v1/people/{with_large}/avatar", params={"size": "large"})
    assert response.status_code == 200 and response.content == PNG_LARGE
    assert response.headers["content-type"] == "image/png"
    card = client.get(f"/api/v1/people/{with_large}/card", params={"level": "people"}).json()
    assert card["avatar_large"] == version_of(PNG_LARGE)


def test_someone_without_one_has_none_and_their_card_says_so(picture: tuple[TestClient, str, str]) -> None:
    client, _with_large, without = picture
    assert client.get(f"/api/v1/people/{without}/avatar", params={"size": "large"}).status_code == 404
    assert client.get(f"/api/v1/people/{without}/card", params={"level": "people"}).json()["avatar_large"] is None


def test_any_other_size_serves_the_usual_picture(picture: tuple[TestClient, str, str]) -> None:
    client, with_large, _without = picture
    usual = client.get(f"/api/v1/people/{with_large}/avatar")
    other = client.get(f"/api/v1/people/{with_large}/avatar", params={"size": "huge"})
    assert other.status_code == 200 and other.content == usual.content != PNG_LARGE


def test_a_snapshot_from_before_the_bigger_picture_serves_none() -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE people (account_id TEXT, avatar BLOB, avatar_type TEXT)")
    from oversight.api.routes.person_card import large_version

    assert large_version(conn, "acc-1") is None


def test_the_scorecard_names_each_persons_bigger_picture(picture: tuple[TestClient, str, str]) -> None:
    client, with_large, without = picture
    body = client.get("/api/v1/people/scorecard", params={"level": "people", "person": [with_large, without]}).json()
    larger = {row["person"]["id"]: row["avatar_large"] for row in body["people"]}
    assert larger == {with_large: version_of(PNG_LARGE), without: None}
