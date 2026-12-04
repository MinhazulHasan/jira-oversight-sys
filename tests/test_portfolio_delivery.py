from __future__ import annotations

import json
import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from oversight.settings import Settings
from oversight.timeutil import to_iso
from tests.test_portfolio import EARLIER, NOW, client_of, make_settings, seed

BOARD_FIELDS = {"project", "period", "finished", "created", "delivered", "cycle_time_days", "within_estimate",
                "not_reopened", "weeks", "findings", "breaches", "warnings"}


@pytest.fixture(scope="module")
def two(tmp_path_factory: pytest.TempPathFactory) -> Settings:
    settings = make_settings(tmp_path_factory.mktemp("portfolio_delivery"), "DEMO,AIL")
    seed(settings, {"AIL": (160, EARLIER), "DEMO": (240, NOW)})
    return settings


@pytest.fixture(scope="module")
def client(two: Settings) -> TestClient:
    return client_of(two)


def figures(client: TestClient, **params: Any) -> dict[str, Any]:
    response = client.get("/api/v1/portfolio/delivery", params=params)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


@pytest.mark.parametrize("days", [30, 60, 90])
def test_each_boards_figures_are_its_overviews(client: TestClient, days: int) -> None:
    body = figures(client, days=days)
    assert body["days"] == days
    assert {board["project"]["key"] for board in body["boards"]} == {"DEMO", "AIL"}
    for board in body["boards"]:
        assert set(board) == BOARD_FIELDS
        key = board["project"]["key"]
        overview = client.get("/api/v1/delivery", params={"project": key, "days": days}).json()
        for field in ("period", "finished", "created", "delivered", "cycle_time_days", "weeks"):
            assert board[field] == overview[field], (key, field)
        assert board["within_estimate"] == overview["rates"]["within_estimate"]
        assert board["not_reopened"] == overview["rates"]["not_reopened"]
        assert board["findings"] == {"fixed": overview["findings"]["fixed"], "new": overview["findings"]["new"]}
        for name in ("breaches", "warnings"):
            assert all(isinstance(board[name][side], int) for side in ("current", "previous")), (key, name)


def test_a_longer_period_holds_at_least_as_many_breaches_and_warnings(client: TestClient) -> None:
    by_days = {days: {board["project"]["key"]: board for board in figures(client, days=days)["boards"]} for days in (30, 60, 90)}
    for key in by_days[30]:
        for name in ("breaches", "warnings"):
            counts = [by_days[days][key][name]["current"] for days in (30, 60, 90)]
            assert counts == sorted(counts), (key, name, counts)


def test_the_board_that_finished_the_most_comes_first(client: TestClient) -> None:
    for days in (30, 60, 90):
        finished = [board["finished"]["current"] for board in figures(client, days=days)["boards"]]
        assert finished == sorted(finished, reverse=True)


def test_only_the_boards_asked_for(client: TestClient) -> None:
    assert [board["project"]["key"] for board in figures(client, board="AIL")["boards"]] == ["AIL"]


def test_thirty_days_unless_asked(client: TestClient) -> None:
    assert figures(client)["days"] == 30


@pytest.mark.parametrize("params", [{"days": "7"}, {"days": "thirty"}, {"colour": "red"}, {"board": "not a key"}])
def test_a_bad_parameter_is_refused(client: TestClient, params: dict[str, str]) -> None:
    assert client.get("/api/v1/portfolio/delivery", params=params).status_code == 422


def test_a_board_not_synced_yet_has_no_card(tmp_path_factory: pytest.TempPathFactory) -> None:
    settings = make_settings(tmp_path_factory.mktemp("portfolio_delivery_one"), "DEMO,AIL")
    seed(settings, {"DEMO": (120, NOW)})
    assert [board["project"]["key"] for board in figures(client_of(settings))["boards"]] == ["DEMO"]


def test_each_problem_counts_by_when_it_happened_in_jira(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, "DEMO")
    seed(settings, {"DEMO": (120, NOW)})  # the rules' first check
    synced = NOW + timedelta(days=1)
    conn = sqlite3.connect(settings.db_file)
    with conn:  # the next sync, a day on
        conn.execute("UPDATE sync_state SET last_synced_at = ? WHERE scope = 'DEMO'", (to_iso(synced),))
    since = conn.execute("SELECT MIN(first_seen_at) FROM findings WHERE project_key = 'DEMO'").fetchone()[0]
    client = client_of(settings, lambda: synced)

    def counts() -> dict[int, tuple[int, int]]:
        return {days: (figures(client, days=days)["boards"][0]["breaches"]["current"],
                       figures(client, days=days)["boards"][0]["warnings"]["current"]) for days in (30, 60)}

    before = counts()

    def finding(number: int, rule: str, severity: str, evidence: dict[str, Any], seen: str, why: str | None = None) -> tuple[Any, ...]:
        return (f"made-up-{number}", rule, "1.0.0", f"DEMO-{9000 + number}", "DEMO", "rule", severity, f"k{number}", "",
                json.dumps(evidence), seen, seen, None if why is None else seen, why, "made-up", None)

    rows = [
        # A stage skipped 45 days ago, found at the first check: in the last 60 days, not the last 30.
        finding(1, "R-FLOW-02", "breach", {"changed_at": to_iso(synced - timedelta(days=45))}, since),
        # One skipped 5 days ago: in both.
        finding(2, "R-FLOW-02", "breach", {"changed_at": to_iso(synced - timedelta(days=5))}, since),
        # Stuck in a status, which Jira dates nowhere: found at the first check, so already there and never counted.
        finding(3, "W-AGE-01", "warning", {}, since),
        # Stuck, first seen after the first check: counted then.
        finding(4, "W-AGE-01", "warning", {}, to_iso(NOW + timedelta(hours=12))),
        # Ignored: never counted.
        finding(5, "R-FLOW-02", "breach", {"changed_at": to_iso(synced - timedelta(days=2))}, since, "ignored"),
    ]
    with conn:
        conn.executemany("INSERT INTO findings VALUES (" + ", ".join("?" * 16) + ")", rows)
    conn.close()
    after = counts()
    assert after[30] == (before[30][0] + 1, before[30][1] + 1)
    assert after[60] == (before[60][0] + 2, before[60][1] + 1)
