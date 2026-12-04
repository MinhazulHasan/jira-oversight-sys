from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from oversight.config import FieldsConfig, ProcessConfig
from oversight.demo import seed_demo
from oversight.derive.run import run_derive
from oversight.rules.catalog import RulesConfig
from oversight.rules.engine import run_rules
from oversight.store.db import Store
from tests.test_api_overview import NOW, make_client, make_settings


@pytest.fixture(scope="module")
def client(tmp_path_factory: pytest.TempPathFactory) -> TestClient:
    settings = make_settings(tmp_path_factory.mktemp("status_tickets"))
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


def get(client: TestClient, params: dict[str, str]) -> dict[str, Any]:
    response = client.get("/api/v1/issues", params=params)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


@pytest.fixture(scope="module")
def mix(client: TestClient) -> list[dict[str, Any]]:
    response = client.get("/api/v1/overview")
    assert response.status_code == 200
    rows: list[dict[str, Any]] = response.json()["status_mix"]
    return rows


def test_each_status_lists_exactly_the_tickets_where_work_sits_now_counts(client: TestClient, mix: list[dict[str, Any]]) -> None:
    for row in mix:
        body = get(client, {"status": row["status"], "page_size": "200"})
        assert body["total"] == row["count"], row["status"]
        assert {item["status"] for item in body["items"]} <= {row["status"]}
        assert all(item["status_category"] == row["status_category"] for item in body["items"])


@pytest.mark.parametrize(("group", "categories"), [("open", {"new", "indeterminate"}), ("not_started", {"new"}),
                                                  ("in_progress", {"indeterminate"})])
def test_each_group_lists_the_tickets_its_summary_counts(client: TestClient, mix: list[dict[str, Any]], group: str,
                                                         categories: set[str]) -> None:
    body = get(client, {"group": group, "page_size": "200"})
    assert body["total"] == sum(row["count"] for row in mix if row["status_category"] in categories)
    assert {item["status_category"] for item in body["items"]} <= categories


def test_open_work_waits_longest_first_and_done_work_finishes_latest_first(client: TestClient, mix: list[dict[str, Any]]) -> None:
    waiting = [item["status_since"] for item in get(client, {"group": "open", "page_size": "200"})["items"] if item["status_since"]]
    assert waiting == sorted(waiting)
    done = next(row["status"] for row in mix if row["status_category"] == "done")
    finished = [item["status_since"] for item in get(client, {"status": done, "page_size": "200"})["items"] if item["status_since"]]
    assert finished == sorted(finished, reverse=True)


def test_pages_follow_on_and_each_ticket_says_who_has_it_and_how_long(client: TestClient, mix: list[dict[str, Any]]) -> None:
    done = next(row for row in mix if row["status_category"] == "done")
    first, second = (get(client, {"status": done["status"], "page": str(page), "page_size": "20"}) for page in (1, 2))
    assert (first["page"], first["page_size"], len(first["items"])) == (1, 20, 20)
    assert not {item["key"] for item in first["items"]} & {item["key"] for item in second["items"]}
    item = first["items"][0]
    assert set(item) == {"key", "summary", "issue_type", "status", "stage", "status_category", "assignee",
                         "status_since", "status_hours", "url"}
    assert item["issue_type"] != "Epic"


def test_a_status_the_board_does_not_use_lists_nothing(client: TestClient) -> None:
    assert get(client, {"status": "No such status"})["total"] == 0


@pytest.mark.parametrize("params", [{}, {"status": "Done", "group": "open"}, {"group": "stuck"}, {"status": "Done", "page": "0"},
                                    {"status": "Done", "page_size": "500"}, {"status": "Done", "colour": "red"}])
def test_a_request_outside_the_contract_is_refused(client: TestClient, params: dict[str, str]) -> None:
    assert client.get("/api/v1/issues", params=params).status_code == 422
