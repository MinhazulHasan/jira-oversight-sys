"""GET /portfolio/sprint: the tickets behind a board's "At risk" on the Portfolio"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from oversight.api.deps import LEVEL_PARAM, PROJECT_PARAM, ApiContext, get_ctx, service_conn
from oversight.api.meta import service_meta
from oversight.api.people import person
from oversight.api.routes.portfolio import _OPEN_SPRINT_FINDINGS_SQL, BOARD_PARAM, SPRINT_RULE, parameter_problems
from oversight.api.timelines import key_number
from oversight.rules.checks import _sprint_objects
from oversight.timeutil import parse_ts, to_iso

router = APIRouter()

_PARAMETERS = frozenset({PROJECT_PARAM, LEVEL_PARAM, BOARD_PARAM})
_FINDINGS_SQL = _OPEN_SPRINT_FINDINGS_SQL.replace("SELECT evidence_json FROM", "SELECT finding_id, evidence_json FROM")
_ISSUES_SQL = """
    SELECT i.issue_key, i.summary, i.issue_type, i.status, i.status_category, i.assignee_id, i.raw_json,
           m.started_at, a.display_name, a.avatar_hash
    FROM issues AS i
    LEFT JOIN issue_metrics AS m ON m.issue_key = i.issue_key
    LEFT JOIN people AS a ON a.account_id = i.assignee_id
    WHERE i.project_key = ?
"""
_SPRINT_FIELDS = ("sprint_id", "name", "end_date", "days_left", "issues", "not_started", "not_done", "overdue",
                  "threshold_days_left", "threshold_share")


def _board(request: Request, ctx: ApiContext) -> str:
    problems = parameter_problems(request, _PARAMETERS)
    keys = [value.strip().upper() for value in request.query_params.getlist(BOARD_PARAM)]
    if not problems and len(keys) != 1:
        problems.append({"loc": ["query", BOARD_PARAM], "msg": "names exactly one board", "type": "value_error"})
    if problems:
        raise HTTPException(422, problems)
    if not any(board.key == keys[0] and board.synced for board in ctx.served().boards):
        raise HTTPException(404, "no synced board by that key")
    return keys[0]


def _at_risk(conn: sqlite3.Connection, key: str, at: str) -> tuple[str, dict[str, Any]] | None:
    """The open sprint finding of the latest-ending sprint, with its evidence; None when the sprint is not at risk."""
    found = []
    for finding_id, raw in conn.execute(_FINDINGS_SQL, (key, SPRINT_RULE, at, at)).fetchall():
        try:
            evidence = json.loads(raw) if raw else {}
            ends = parse_ts(evidence["end_date"])
            sprint_id = int(evidence["sprint_id"])
        except (KeyError, TypeError, ValueError, OverflowError):
            continue  # evidence written by another engine version: nothing to say of it
        found.append((ends, finding_id, {**evidence, "sprint_id": sprint_id}))
    if not found:
        return None
    _ends, finding_id, evidence = max(found, key=lambda item: item[0])
    return finding_id, evidence


@router.get("/portfolio/sprint")
def get_portfolio_sprint(
    request: Request,
    ctx: ApiContext = Depends(get_ctx),
    conn: sqlite3.Connection = Depends(service_conn),
) -> dict[str, Any]:
    """The sprint W-SPR-01 holds at risk on one board, and the tickets that make it so, as the rule counted them."""
    key = _board(request, ctx)
    risk = _at_risk(conn, key, to_iso(ctx.now()))
    if risk is None:
        raise HTTPException(404, "this board's sprint is not at risk")
    finding_id, evidence = risk
    board = replace(ctx, selected=key)
    excluded = {name.casefold() for name in board.rules.defaults.exclude_types}
    field_id = ctx.fields.id_of("sprint")
    members = []
    for row in conn.execute(_ISSUES_SQL, (key,)).fetchall():
        try:
            raw = json.loads(row[6]) if row[6] else {}
        except ValueError:
            continue
        if not isinstance(raw, dict) or (row[2] or "").casefold() in excluded:
            continue
        if any(str(sprint.get("id")) == str(evidence["sprint_id"]) for sprint in _sprint_objects(raw, field_id)):
            members.append(row)
    overdue = bool(evidence.get("overdue"))
    # Past its end the rule counts the work not done; before it, the work not started.
    behind = [row for row in members if row[4] != "done" and (overdue or not row[7])]
    behind.sort(key=lambda row: (key_number(row[0]) or 0, row[0]))
    return {
        "meta": service_meta(conn, ctx),
        "board": {"key": key, "name": ctx.process.project(key).name or key},
        "sprint": {field: evidence.get(field) for field in _SPRINT_FIELDS},
        "finding_id": finding_id,
        "counted": "not_done" if overdue else "not_started",
        "tickets": [
            {"key": row[0], "summary": row[1] or "", "issue_type": row[2], "status": row[3], "status_category": row[4],
             "assignee": person(row[5], row[8], row[9]), "url": ctx.jira_url(row[0])}
            for row in behind
        ],
    }
