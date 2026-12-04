from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from oversight.config import FieldsConfig, ProcessConfig
from oversight.demo import seed_demo
from oversight.derive.run import run_derive
from oversight.rules.catalog import RulesConfig
from oversight.rules.engine import run_rules
from oversight.store.db import SCHEMA_VERSION, Store
from oversight.timeutil import to_iso
from tests.test_api_overview import NOW, make_client, make_settings

PEOPLE = {"level": "people"}


@pytest.fixture(scope="module")
def client(tmp_path_factory: pytest.TempPathFactory) -> TestClient:
    settings = make_settings(tmp_path_factory.mktemp("hidden_people"))
    process = ProcessConfig.load(settings.process_file)
    store = Store.open(settings.db_file)
    try:
        seed_demo(store, now=NOW, seed=20261104)
        run_derive(store, process, projects=["DEMO"], now=lambda: NOW)
        run_rules(store, process, RulesConfig.load(settings.rules_file), FieldsConfig.load(settings.fields_file),
                  projects=["DEMO"], now=lambda: NOW)
    finally:
        store.close()
    return make_client(settings, NOW)


def get(client: TestClient, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
    response = client.get(f"/api/v1{path}", params=params)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def put(client: TestClient, body: object) -> Any:
    return client.put("/api/v1/people/hidden", params=PEOPLE, json=body)


def ids(rows: list[dict[str, Any]]) -> list[str]:
    return [row["person"]["id"] for row in rows if row.get("person")]


@pytest.fixture
def lead(client: TestClient) -> Iterator[dict[str, Any]]:
    """The first person on the board, hidden for the test and shown again after it."""
    person: dict[str, Any] = get(client, "/people/hidden", PEOPLE)["people"][0]["person"]
    assert put(client, {"hide": [person["id"]]}).status_code == 200
    yield person
    assert put(client, {"show": [person["id"]]}).status_code == 200


def test_the_board_s_people_are_listed_and_no_one_is_hidden_at_first(client: TestClient) -> None:
    body = get(client, "/people/hidden", PEOPLE)
    directory = get(client, "/people/directory")["people"]
    assigned = {row["person"]["id"] for row in get(client, "/people")["people"] if row["person"]}
    # In the directory's order: everyone with tickets here, or assigned one; a member with none is not listed.
    expected = [entry["person"] for entry in directory if entry["tickets"] > 0 or entry["person"]["id"] in assigned]
    assert [entry["person"] for entry in body["people"]] == expected
    assert all(entry["hidden"] is False and entry["hidden_by"] is None and entry["hidden_at"] is None
               for entry in body["people"])


def test_a_member_with_no_tickets_is_not_listed_until_hidden(client: TestClient) -> None:
    directory = get(client, "/people/directory")["people"]
    idle = next((entry["person"]["id"] for entry in directory if entry["tickets"] == 0), None)
    if idle is None:
        pytest.skip("every member of the demo board holds tickets")
    assert idle not in ids(get(client, "/people/hidden", PEOPLE)["people"])
    put(client, {"hide": [idle]})
    try:
        assert idle in ids(get(client, "/people/hidden", PEOPLE)["people"])
    finally:
        put(client, {"show": [idle]})
    assert idle not in ids(get(client, "/people/hidden", PEOPLE)["people"])


def test_only_people_level_reads_or_changes_it(client: TestClient) -> None:
    assert client.get("/api/v1/people/hidden").status_code == 403
    assert client.put("/api/v1/people/hidden", json={"hide": []}).status_code == 403
    assert client.get("/api/v1/people/hidden", params={**PEOPLE, "days": "30"}).status_code == 422


def test_a_hidden_person_leaves_every_list_with_who_hid_them_and_when(client: TestClient, lead: dict[str, Any]) -> None:
    entry = next(entry for entry in get(client, "/people/hidden", PEOPLE)["people"] if entry["person"]["id"] == lead["id"])
    assert (entry["hidden"], entry["hidden_by"], entry["hidden_at"]) == (True, "Local (sign-in off)", to_iso(NOW))
    assert lead["id"] not in ids(get(client, "/people")["people"])
    assert lead["id"] not in ids(get(client, "/people/directory")["people"])
    assert lead["id"] not in ids(get(client, "/people/scorecard", PEOPLE)["people"])
    assert lead["id"] not in [entry["value"] for entry in get(client, "/findings")["facets"]["people"]]


def test_hiding_someone_changes_no_figure(client: TestClient) -> None:
    def figures() -> tuple[Any, ...]:
        overview = get(client, "/overview")
        return (overview["totals"], overview["coverage"], get(client, "/delivery"),
                get(client, "/people/scorecard", PEOPLE)["board"], get(client, "/findings")["total"])

    before = figures()
    person = get(client, "/people/hidden", PEOPLE)["people"][0]["person"]["id"]
    assert put(client, {"hide": [person]}).status_code == 200
    try:
        after = figures()
    finally:
        put(client, {"show": [person]})
    strip = [{key: value for key, value in part.items() if key != "meta"} if isinstance(part, dict) else part for part in before]
    assert [{key: value for key, value in part.items() if key != "meta"} if isinstance(part, dict) else part
            for part in after] == strip


def test_a_hidden_person_s_own_scorecard_still_answers_when_asked_for(client: TestClient, lead: dict[str, Any]) -> None:
    body = get(client, "/people/scorecard", {**PEOPLE, "person": lead["id"]})
    assert ids(body["people"]) == [lead["id"]]


def test_showing_brings_them_back_everywhere(client: TestClient) -> None:
    person = get(client, "/people/hidden", PEOPLE)["people"][0]["person"]["id"]
    put(client, {"hide": [person]})
    body = put(client, {"show": [person]}).json()
    assert next(entry for entry in body["people"] if entry["person"]["id"] == person)["hidden"] is False
    assert person in ids(get(client, "/people/directory")["people"])
    assert person in ids(get(client, "/people/scorecard", PEOPLE)["people"])


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"hide": [], "colour": "red"}, "colour"),
        ({"hide": ["acc-01"]}, "hide"),
        ({"hide": "p0123456789ab"}, "hide"),
        ({"hide": ["p0123456789ab", "p0123456789ab"]}, "hide"),
        ({"hide": ["p0123456789ab"], "show": ["p0123456789ab"]}, "show"),
        ({"hide": ["p0123456789ab"]}, "hide"),  # well formed, but no one on the board
        ([], "body"),
    ],
)
def test_a_change_outside_the_contract_is_refused_and_changes_nothing(client: TestClient, body: object, field: str) -> None:
    before = get(client, "/people/hidden", PEOPLE)["people"]
    response = put(client, body)
    assert response.status_code == 422
    assert response.json()["code"] == "hidden_invalid"
    assert field in [error["field"] for error in response.json()["errors"]]
    assert get(client, "/people/hidden", PEOPLE)["people"] == before


def test_a_version_12_snapshot_gains_the_hidden_people_table_and_keeps_everything_else(tmp_path: Path) -> None:
    path = tmp_path / "v12.sqlite"
    with Store.open(path) as store:
        store.conn.execute("INSERT INTO sync_state (scope, last_synced_at, account_timezone) VALUES ('DEMO', ?, 'UTC')",
                           (to_iso(NOW),))
    conn = sqlite3.connect(path)
    conn.executescript("DROP TABLE hidden_people; PRAGMA user_version = 12;")
    conn.close()
    with Store.open(path) as store:  # any command's first open migrates
        assert store.query_one("PRAGMA user_version")[0] == SCHEMA_VERSION == 14
        assert (store.count("sync_state"), store.count("hidden_people")) == (1, 0)
