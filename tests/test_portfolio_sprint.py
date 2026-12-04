from __future__ import annotations

import json
import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from oversight.config import FieldsConfig, ProcessConfig
from oversight.demo import _ACTIVE_SPRINT_ENDS_IN
from oversight.rules.catalog import RulesConfig
from oversight.rules.engine import run_rules
from oversight.store.db import Store
from tests.test_portfolio import NOW, client_of, make_settings, seed

FIELDS = {"sprint_id", "name", "end_date", "days_left", "issues", "not_started", "not_done", "overdue",
          "threshold_days_left", "threshold_share"}


def open_finding(db: Path) -> tuple[str, dict[str, Any]]:
    conn = sqlite3.connect(db)
    try:
        [(finding_id, evidence)] = conn.execute(
            "SELECT finding_id, evidence_json FROM findings WHERE rule_id = 'W-SPR-01' AND resolved_at IS NULL").fetchall()
    finally:
        conn.close()
    return finding_id, json.loads(evidence)


def test_a_sprint_past_its_end_lists_the_work_not_done_exactly_as_the_rule_counted_it(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, "DEMO")
    seed(settings, {"DEMO": (120, NOW)})
    later = NOW + _ACTIVE_SPRINT_ENDS_IN + timedelta(days=2)
    with Store.open(settings.db_file) as store:
        run_rules(store, ProcessConfig.load(settings.process_file), RulesConfig.load(settings.rules_file),
                  FieldsConfig.load(settings.fields_file), projects=["DEMO"], now=lambda: later)
    finding_id, evidence = open_finding(settings.db_file)
    client = client_of(settings, lambda: later)
    response = client.get("/api/v1/portfolio/sprint", params={"board": "DEMO"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["board"]["key"] == "DEMO"
    assert set(body["sprint"]) == FIELDS and body["sprint"]["sprint_id"] == evidence["sprint_id"]
    assert body["sprint"]["overdue"] is True and body["counted"] == "not_done"
    assert body["finding_id"] == finding_id
    assert len(body["tickets"]) == evidence["not_done"] > 0
    assert all(ticket["status_category"] != "done" for ticket in body["tickets"])
    assert set(body["tickets"][0]) == {"key", "summary", "issue_type", "status", "status_category", "assignee", "url"}
    keys = [ticket["key"] for ticket in body["tickets"]]
    assert keys == sorted(keys, key=lambda key: int(key.split("-")[1]))
    # The Portfolio row says the same: why, as the rule measured it.
    row = client.get("/api/v1/portfolio").json()["boards"][0]
    assert row["sprint_risk"]["not_done"] == len(body["tickets"])


def test_a_board_whose_sprint_is_not_at_risk_has_nothing_to_show(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, "DEMO")
    seed(settings, {"DEMO": (120, NOW)})
    client = client_of(settings)
    held = client.get("/api/v1/portfolio").json()["boards"][0]["sprint_at_risk"]
    response = client.get("/api/v1/portfolio/sprint", params={"board": "DEMO"})
    if held:
        assert response.status_code == 200 and response.json()["counted"] == "not_started"
        assert len(response.json()["tickets"]) == response.json()["sprint"]["not_started"]
    else:
        assert response.status_code == 404


@pytest.mark.parametrize("params", [{}, [("board", "DEMO"), ("board", "AIL")], {"board": "not a key"}, {"colour": "red"}])
def test_it_takes_exactly_one_board(tmp_path: Path, params: Any) -> None:
    settings = make_settings(tmp_path, "DEMO")
    seed(settings, {"DEMO": (60, NOW)})
    assert client_of(settings).get("/api/v1/portfolio/sprint", params=params).status_code == 422


def test_a_board_not_served_or_not_synced_is_not_found(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, "DEMO,AIL")
    seed(settings, {"DEMO": (60, NOW)})
    client = client_of(settings)
    assert client.get("/api/v1/portfolio/sprint", params={"board": "AIL"}).status_code == 404
    assert client.get("/api/v1/portfolio/sprint", params={"board": "NOPE"}).status_code == 404
