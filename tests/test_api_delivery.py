from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from oversight.config import FieldsConfig, ProcessConfig
from oversight.demo import seed_demo
from oversight.derive.run import run_derive
from oversight.rules.catalog import RulesConfig
from oversight.rules.engine import run_rules
from oversight.settings import Settings
from oversight.store.db import Store
from oversight.timeutil import parse_ts, to_iso
from tests.test_api_overview import FIRST_RUN, NOW, SECOND_RUN, is_timestamp, make_client, make_settings

RATES = ("within_estimate", "not_reopened", "estimated_before_start", "code_review", "every_stage", "time_logged")
SCORECARD = {"within_estimate": "within_estimate", "estimated_before_start": "estimated_before_start",
             "time_logged": "time_logged", "not_reopened": "reopened", "every_stage": "skipped_stage"}


@pytest.fixture(scope="module")
def demo(tmp_path_factory: pytest.TempPathFactory) -> Settings:
    settings = make_settings(tmp_path_factory.mktemp("delivery_demo"))
    process = ProcessConfig.load(settings.process_file)
    rules = RulesConfig.load(settings.rules_file)
    fields = FieldsConfig.load(settings.fields_file)
    store = Store.open(settings.db_file)
    try:
        seed_demo(store, now=NOW, seed=20261104)
        run_derive(store, process, projects=["DEMO"], now=lambda: NOW)
        for moment in (FIRST_RUN, SECOND_RUN, NOW):
            run_rules(store, process, rules, fields, projects=["DEMO"], now=lambda moment=moment: moment)
    finally:
        store.close()
    return settings


@pytest.fixture(scope="module")
def client(demo: Settings) -> TestClient:
    return make_client(demo, NOW)


def delivery(client: TestClient, days: int | None = None) -> dict[str, Any]:
    response = client.get("/api/v1/delivery" if days is None else f"/api/v1/delivery?days={days}")
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def scorecard(client: TestClient, days: int) -> dict[str, Any]:
    response = client.get(f"/api/v1/people/scorecard?days={days}&level=people")
    assert response.status_code == 200, response.text
    values: dict[str, Any] = response.json()["board"]["values"]
    return values


def test_the_period_defaults_to_30_days_and_the_previous_one_ends_just_before_it(client: TestClient) -> None:
    body = delivery(client)
    period = body["period"]
    assert period["days"] == 30
    assert period["to"] == to_iso(NOW)
    assert period["from"] == to_iso(NOW - timedelta(days=30))
    assert period["previous_from"] == to_iso(NOW - timedelta(days=60))
    assert period["previous_to"] == to_iso(NOW - timedelta(days=30, milliseconds=1))
    assert set(body) == {"meta", "period", "tracking_since", "effort_limit", "finished", "created", "delivered",
                         "cycle_time_days", "rates", "weeks", "backlog", "findings", "attention"}
    assert set(body["rates"]) == set(RATES)
    assert body["delivered"]["unit"] == "points"


@pytest.mark.parametrize("days", [30, 90])
def test_finished_work_and_the_rates_match_the_people_page(client: TestClient, days: int) -> None:
    body, board = delivery(client, days), scorecard(client, days)
    assert body["finished"]["current"] == board["done_in_period"]["value"]
    for name, key in SCORECARD.items():
        mine, theirs = body["rates"][name], board[key]
        assert mine["denominator"] == theirs["denominator"], name
        flipped = name in ("not_reopened", "every_stage")
        expected = theirs["denominator"] - theirs["numerator"] if flipped else theirs["numerator"]
        assert mine["numerator"] == expected, name


def test_a_board_that_records_no_code_review_says_why(client: TestClient) -> None:
    review = delivery(client)["rates"]["code_review"]
    assert review == {"value": None, "numerator": None, "denominator": None, "previous": None, "measurable": False,
                      "reason": "This board doesn't record code review in Jira."}


@pytest.mark.parametrize("days", [30, 60, 90])
def test_the_weeks_cover_the_period_exactly_and_add_up_to_its_totals(client: TestClient, days: int) -> None:
    body = delivery(client, days)
    weeks = body["weeks"]
    assert weeks[0]["from"] == body["period"]["from"]
    assert weeks[-1]["to"] == body["period"]["to"]
    for before, after in zip(weeks, weeks[1:], strict=False):
        assert date.fromisoformat(after["week"]).weekday() == 0
        end, start = parse_ts(before["to"]), parse_ts(after["from"])
        assert end is not None and start is not None and start - end == timedelta(milliseconds=1)
    assert sum(week["finished"] for week in weeks) == body["finished"]["current"]
    assert sum(week["created"] for week in weeks) == body["created"]["current"]


def test_findings_have_no_previous_figure_before_the_rules_first_ran(client: TestClient) -> None:
    body = delivery(client)
    assert body["tracking_since"] == to_iso(FIRST_RUN)
    assert body["findings"]["fixed"]["previous"] is None
    assert body["findings"]["new"]["previous"] is None


def test_attention_is_the_three_oldest_open_breaches(client: TestClient) -> None:
    attention = delivery(client)["attention"]
    assert 0 < len(attention) <= 3
    assert all(item["severity"] == "breach" and is_timestamp(item["opened_at"]) for item in attention)
    assert [item["opened_at"] for item in attention] == sorted(item["opened_at"] for item in attention)


@pytest.mark.parametrize(
    ("query", "problem"),
    [("days=7", "days"), ("days=30&days=60", "days"), ("person=p0123456789ab", "person")],
)
def test_parameters_outside_the_contract_are_refused(client: TestClient, query: str, problem: str) -> None:
    response = client.get(f"/api/v1/delivery?{query}")
    assert response.status_code == 422
    assert problem in [entry["loc"][1] for entry in response.json()["detail"]]


# --- a hand-built board: every figure worked out by hand --------------------------------------

SINCE = NOW - timedelta(days=30)  # 2026-10-05T14:30Z
ISSUES = [
    # key, type, status, category, created, points
    ("DEMO-1", "Task", "Done", "done", "2026-09-01T09:00:00.000Z", 3.0),
    ("DEMO-2", "Task", "Done", "done", "2026-09-10T09:00:00.000Z", 5.0),
    ("DEMO-3", "Task", "In Progress", "indeterminate", "2026-10-10T09:00:00.000Z", 2.0),
    ("DEMO-4", "Task", "Done", "done", "2026-08-01T09:00:00.000Z", None),
    ("DEMO-5", "Epic", "Done", "done", "2026-09-01T09:00:00.000Z", 13.0),
]
METRICS = [
    # key, done, cycle hours, reopened
    ("DEMO-1", "2026-10-20T09:00:00.000Z", 48.0, 0),
    ("DEMO-2", "2026-09-20T09:00:00.000Z", 24.0, 0),
    ("DEMO-4", "2026-11-03T09:00:00.000Z", 96.0, 1),
    ("DEMO-5", "2026-10-15T09:00:00.000Z", 500.0, 0),
]
INTERVALS = [
    ("DEMO-1", "To Do", "backlog", "2026-09-01T09:00:00.000Z", "2026-10-01T09:00:00.000Z"),
    ("DEMO-1", "In Progress", "development", "2026-10-01T09:00:00.000Z", "2026-10-20T09:00:00.000Z"),
    ("DEMO-1", "Done", "done", "2026-10-20T09:00:00.000Z", None),
    ("DEMO-2", "In Progress", "development", "2026-09-10T09:00:00.000Z", "2026-09-20T09:00:00.000Z"),
    ("DEMO-2", "Done", "done", "2026-09-20T09:00:00.000Z", None),
    ("DEMO-3", "In Progress", "development", "2026-10-10T09:00:00.000Z", None),
    ("DEMO-4", "In Progress", "development", "2026-08-01T09:00:00.000Z", "2026-10-01T09:00:00.000Z"),
    ("DEMO-4", "Done", "done", "2026-10-01T09:00:00.000Z", "2026-10-10T09:00:00.000Z"),
    ("DEMO-4", "In Progress", "development", "2026-10-10T09:00:00.000Z", "2026-11-03T09:00:00.000Z"),
    ("DEMO-4", "Done", "done", "2026-11-03T09:00:00.000Z", None),
    ("DEMO-5", "In Progress", "development", "2026-09-01T09:00:00.000Z", None),
]
FINDINGS = [
    # rule, severity, issue, first seen, cleared
    ("R-EST-01", "breach", "DEMO-3", "2026-10-10T10:00:00.000Z", None),
    ("W-AGE-01", "warning", "DEMO-1", "2026-07-01T10:00:00.000Z", "2026-10-20T10:00:00.000Z"),
    ("R-EST-01", "breach", "DEMO-2", "2026-07-01T10:00:00.000Z", "2026-09-20T10:00:00.000Z"),
    ("W-AGE-01", "warning", "DEMO-4", "2026-09-15T10:00:00.000Z", None),
]


def build_board(path: Path) -> None:
    store = Store.open(path)
    try:
        conn = store.conn
        conn.execute("INSERT INTO sync_state (scope, last_synced_at, account_timezone) VALUES ('DEMO', ?, 'UTC')",
                     (to_iso(NOW),))
        for number, (key, kind, status, category, created, points) in enumerate(ISSUES, 1):
            conn.execute(
                "INSERT INTO issues (issue_key, issue_id, project_key, issue_type, summary, status, status_category,"
                " created_at, story_points) VALUES (?, ?, 'DEMO', ?, ?, ?, ?, ?, ?)",
                (key, str(10000 + number), kind, f"Work item {number}", status, category, created, points),
            )
        conn.executemany(
            "INSERT INTO issue_metrics (issue_key, done_at, cycle_time_h, skipped_stages, reopen_count)"
            " VALUES (?, ?, ?, '[]', ?)",
            METRICS,
        )
        for seq, (key, status, stage, entered, left) in enumerate(INTERVALS):
            conn.execute(
                "INSERT INTO status_intervals (issue_key, seq, status, stage, entered_at, left_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (key, seq, status, stage, entered, left),
            )
        for number, (rule_id, severity, issue_key, first, cleared) in enumerate(FINDINGS, 1):
            conn.execute(
                "INSERT INTO findings (finding_id, rule_id, rule_version, issue_key, project_key, kind, severity,"
                " evidence_key, message, first_seen_at, last_seen_at, resolved_at, resolved_why)"
                " VALUES (?, ?, '0.1.0', ?, 'DEMO', ?, ?, ?, 'test', ?, ?, ?, ?)",
                (f"{number:032x}", rule_id, issue_key, severity, severity, f"{rule_id}:{issue_key}", first,
                 cleared or to_iso(NOW), cleared, "cleared" if cleared else None),
            )
        conn.commit()
    finally:
        store.close()


@pytest.fixture(scope="module")
def board(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    settings = make_settings(tmp_path_factory.mktemp("delivery_board"))
    build_board(settings.db_file)
    return delivery(make_client(settings, NOW))


def test_finished_created_and_delivered_count_the_work_and_leave_epics_out(board: dict[str, Any]) -> None:
    assert board["finished"] == {"current": 2, "previous": 1}  # DEMO-1 and DEMO-4; DEMO-2
    assert board["created"] == {"current": 1, "previous": 1}  # DEMO-3; DEMO-2
    assert board["delivered"] == {"unit": "points", "current": 3.0, "previous": 5.0}  # DEMO-4 has no points


def test_cycle_time_is_the_median_in_days(board: dict[str, Any]) -> None:
    assert board["cycle_time_days"] == {"current": 3.0, "previous": 1.0}  # median of 48 h and 96 h; 24 h


def test_the_backlog_reads_each_ticket_s_status_when_the_period_began(board: dict[str, Any]) -> None:
    # Open then: DEMO-1 (in progress). Done then: DEMO-2 and DEMO-4 (reopened later). Not yet created: DEMO-3.
    assert board["backlog"] == {"open": 1, "open_at_start": 1}


def test_right_first_time_counts_the_finished_work_never_reopened(board: dict[str, Any]) -> None:
    rate = board["rates"]["not_reopened"]
    assert (rate["numerator"], rate["denominator"], rate["value"], rate["previous"]) == (1, 2, 50, 100)


def test_findings_fixed_and_new_in_each_period(board: dict[str, Any]) -> None:
    assert board["tracking_since"] == "2026-07-01T10:00:00.000Z"
    assert board["findings"] == {
        "fixed": {"current": 1, "previous": 1},
        "new": {"current": 1, "previous": 1},
        "open": 2,
        "open_at_start": 2,
        "open_breaches": 1,
    }
    assert [item["issue_key"] for item in board["attention"]] == ["DEMO-3"]


def test_the_weeks_of_the_hand_built_board(board: dict[str, Any]) -> None:
    weeks = {week["week"]: (week["finished"], week["created"]) for week in board["weeks"]}
    assert weeks == {"2026-10-05": (0, 1), "2026-10-12": (0, 0), "2026-10-19": (1, 0), "2026-10-26": (0, 0),
                     "2026-11-02": (1, 0)}
    assert board["weeks"][0]["from"] == to_iso(SINCE)
