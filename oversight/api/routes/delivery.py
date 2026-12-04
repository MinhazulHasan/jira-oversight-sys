from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from oversight.api.aggregates import FIXED, Finding, first_sightings, load_findings, open_at
from oversight.api.deps import LEVEL_PARAM, PROJECT_PARAM, ApiContext, get_ctx, read_conn, service_conn
from oversight.api.meta import build_meta, service_meta
from oversight.api.routes.overview import tracking_since
from oversight.api.routes.portfolio import BOARD_PARAM, listed, oldest_breaches, parameter_problems
from oversight.api.scorecard import Board, Period, Ticket, load_board, percent, shares
from oversight.api.timelines import Categories, contract_stage
from oversight.ask.catalog import _rows
from oversight.stats import median
from oversight.timeutil import parse_ts, to_iso

router = APIRouter()

DAYS: tuple[int, ...] = (30, 60, 90)
DEFAULT_DAYS = 30
ATTENTION = 3
_PARAMETERS = frozenset({PROJECT_PARAM, "days"})
_TICK = timedelta(milliseconds=1)  # the storage format's precision: the previous period ends just before this one
# Each rate the page shows: the scorecard measure it reads, and whether it counts the tickets the measure doesn't.
RATES: dict[str, tuple[str, bool]] = {
    "within_estimate": ("within_estimate", False),
    "not_reopened": ("reopened", True),
    "estimated_before_start": ("estimated_before_start", False),
    "code_review": ("code_review", False),
    "every_stage": ("skipped_stage", True),
    "time_logged": ("time_logged", False),
}
_SIZES_SQL = """
    SELECT i.issue_key, i.issue_type, i.created_at, i.story_points, i.original_estimate_s, m.cycle_time_h
    FROM issues AS i LEFT JOIN issue_metrics AS m ON m.issue_key = i.issue_key
    WHERE i.project_key = ?
"""
# The status each issue was in at a moment: the interval that holds it.
_STATUS_AT_SQL = """
    SELECT si.issue_key, si.status AS then_status, si.stage, i.status, i.status_category
    FROM status_intervals AS si JOIN issues AS i ON i.issue_key = si.issue_key
    WHERE i.project_key = ? AND si.entered_at <= ? AND (si.left_at IS NULL OR si.left_at > ?)
"""


def _days(request: Request, problems: list[dict[str, Any]]) -> int:
    days = request.query_params.get("days", str(DEFAULT_DAYS))
    if days not in {str(choice) for choice in DAYS}:
        problems.append({"loc": ["query", "days"], "msg": "must be 30, 60 or 90", "type": "value_error"})
    if problems:
        raise HTTPException(422, problems)
    return int(days)


def delivery_days(request: Request) -> int:
    """The period asked for (30, 60 or 90 days); a 422 naming every problem otherwise."""
    query = request.query_params
    problems: list[dict[str, Any]] = []
    for name in dict.fromkeys(query.keys()):
        if name not in _PARAMETERS:
            problems.append({"loc": ["query", name], "msg": "is not a parameter of this endpoint", "type": "unknown"})
        elif len(query.getlist(name)) > 1:
            problems.append({"loc": ["query", name], "msg": "may be given only once", "type": "repeated"})
    return _days(request, problems)


def portfolio_delivery_days(request: Request) -> int:
    """The Portfolio's period, its boards checked as GET /portfolio checks them."""
    return _days(request, parameter_problems(request, frozenset({PROJECT_PARAM, LEVEL_PARAM, BOARD_PARAM, "days"})))


@dataclass(frozen=True)
class Size:
    issue_type: str | None
    created_at: str | None
    points: float | None
    estimate_h: float | None
    cycle_time_h: float | None


@dataclass(frozen=True)
class Figures:
    """One board's period, read once: what both the Overview's and the Portfolio's figures are made of."""
    board: Board
    current: Period
    previous: Period
    sizes: dict[str, Size]
    unit: str
    now_done: list[Ticket]
    before_done: list[Ticket]
    created: list[str]
    findings: list[Finding]
    since: str | None

    def period(self) -> dict[str, Any]:
        return {"days": self.current.days, "from": self.current.since, "to": self.current.until,
                "previous_from": self.previous.since, "previous_to": self.previous.until}

    def delivered(self) -> dict[str, Any]:
        return {
            "finished": {"current": len(self.now_done), "previous": len(self.before_done)},
            "created": {"current": _within(self.created, self.current), "previous": _within(self.created, self.previous)},
            "delivered": {"unit": self.unit, "current": _delivered(self.now_done, self.sizes, self.unit),
                          "previous": _delivered(self.before_done, self.sizes, self.unit)},
            "cycle_time_days": {"current": _cycle_days(self.now_done, self.sizes),
                                "previous": _cycle_days(self.before_done, self.sizes)},
        }


def figures(conn: sqlite3.Connection, ctx: ApiContext, days: int) -> Figures:
    board = load_board(conn, ctx)
    current, previous = periods(board.as_of, days)
    sizes = _sizes(conn, ctx.project)
    return Figures(
        board=board, current=current, previous=previous, sizes=sizes,
        unit="points" if ctx.process.estimate_for(ctx.project).basis == "points" else "hours",
        now_done=_finished(board, current), before_done=_finished(board, previous), created=_created(sizes, board),
        findings=load_findings(conn, ctx.project), since=tracking_since(conn, ctx.project),
    )


@router.get("/delivery")
def get_delivery(
    days: int = Depends(delivery_days),
    ctx: ApiContext = Depends(get_ctx),
    conn: sqlite3.Connection = Depends(read_conn),
) -> dict[str, Any]:
    got = figures(conn, ctx, days)
    board, current, previous = got.board, got.current, got.previous
    return {
        "meta": build_meta(conn, ctx),
        "period": got.period(),
        "tracking_since": got.since,
        "effort_limit": board.effort_limit,
        **got.delivered(),
        "rates": rates(board, current, previous),
        "weeks": weeks(current, got.now_done, got.created),
        "backlog": {"open": sum(1 for ticket in board.work if ticket.open),
                    "open_at_start": open_at_start(conn, ctx, board, current.since, got.sizes)},
        "findings": finding_totals(got.findings, current, previous, got.since),
        "attention": oldest_breaches(conn, ctx, ctx.project, ctx.now())[:ATTENTION],
    }


@router.get("/portfolio/delivery")
def get_portfolio_delivery(
    request: Request,
    days: int = Depends(portfolio_delivery_days),
    ctx: ApiContext = Depends(get_ctx),
    conn: sqlite3.Connection = Depends(service_conn),
) -> dict[str, Any]:
    """Each synced board's period at a glance, the board that finished the most first (the service's order on a tie)."""
    boards = []
    for listed_board in listed(request, ctx):
        if not listed_board.synced:
            continue
        board_ctx = replace(ctx, selected=listed_board.key)
        got = figures(conn, board_ctx, days)
        shown = rates(got.board, got.current, got.previous)
        found = finding_totals(got.findings, got.current, got.previous, got.since)
        boards.append({
            "project": {"key": listed_board.key, "name": ctx.process.project(listed_board.key).name or listed_board.key},
            "period": got.period(),
            **got.delivered(),
            "within_estimate": shown["within_estimate"],
            "not_reopened": shown["not_reopened"],
            "weeks": weeks(got.current, got.now_done, got.created),
            "findings": {"fixed": found["fixed"], "new": found["new"]},
            "breaches": raised(conn, listed_board.key, "breach", got.current, got.previous, got.since),
            "warnings": raised(conn, listed_board.key, "warning", got.current, got.previous, got.since),
        })
    boards.sort(key=lambda row: -row["finished"]["current"])
    return {"meta": service_meta(conn, ctx), "days": days, "boards": boards}


def periods(as_of: str, days: int) -> tuple[Period, Period]:
    """The last `days` days to the snapshot's as-of, and the same length just before them"""
    until = parse_ts(as_of)
    assert until is not None
    since = until - timedelta(days=days)
    current = Period(days=days, since=_iso(since), until=_iso(until))
    previous = Period(days=days, since=_iso(since - timedelta(days=days)), until=_iso(since - _TICK))
    return current, previous


def _iso(moment: datetime) -> str:
    text = to_iso(moment)
    assert text is not None
    return text


def _sizes(conn: sqlite3.Connection, project: str) -> dict[str, Size]:
    found: dict[str, Size] = {}
    for row in _rows(conn, _SIZES_SQL, (project,)):
        seconds = row["original_estimate_s"]
        found[row["issue_key"]] = Size(
            issue_type=row["issue_type"],
            created_at=row["created_at"],
            points=row["story_points"],
            estimate_h=seconds / 3600 if seconds else None,
            cycle_time_h=row["cycle_time_h"],
        )
    return found


def _finished(board: Board, period: Period) -> list[Ticket]:
    return list(shares(board, period, board.work)["done_in_period"].counted)


def _created(sizes: dict[str, Size], board: Board) -> list[str]:
    """When each piece of the board's work was created (Epics left out, as the scorecard leaves them)"""
    work = {ticket.issue_key for ticket in board.work}
    return sorted(size.created_at for key, size in sizes.items() if key in work and size.created_at)


def _within(moments: Iterable[str], period: Period) -> int:
    return sum(1 for at in moments if period.holds(at))


def _delivered(done: Sequence[Ticket], sizes: dict[str, Size], unit: str) -> float:
    total = 0.0
    for ticket in done:
        size = sizes.get(ticket.issue_key)
        value = (size.points if unit == "points" else size.estimate_h) if size is not None else None
        total += value if value is not None and value > 0 else 0.0
    return round(total, 1)


def _cycle_days(done: Sequence[Ticket], sizes: dict[str, Size]) -> float | None:
    hours = [size.cycle_time_h for ticket in done
             if (size := sizes.get(ticket.issue_key)) is not None and size.cycle_time_h is not None]
    middle = median(hours)
    return round(middle / 24, 1) if middle is not None else None


def rates(board: Board, current: Period, previous: Period) -> dict[str, dict[str, Any]]:
    now, before = shares(board, current, board.work), shares(board, previous, board.work)
    found: dict[str, dict[str, Any]] = {}
    for name, (key, flipped) in RATES.items():
        reason = board.reason(key, current)
        if reason is not None:
            found[name] = {"value": None, "numerator": None, "denominator": None, "previous": None,
                           "measurable": False, "reason": reason}
            continue
        numerator, denominator = _counts(now[key].counted, now[key].tickets, flipped)
        past = None
        if board.reason(key, previous) is None:
            then, among = _counts(before[key].counted, before[key].tickets, flipped)
            past = percent(then, among) if among else None
        found[name] = {"value": percent(numerator, denominator) if denominator else None, "numerator": numerator,
                       "denominator": denominator, "previous": past, "measurable": True, "reason": None}
    return found


def _counts(counted: Sequence[Ticket], among: Sequence[Ticket], flipped: bool) -> tuple[int, int]:
    return (len(among) - len(counted) if flipped else len(counted)), len(among)


def weeks(period: Period, done: Sequence[Ticket], created: Sequence[str]) -> list[dict[str, Any]]:
    """Monday-to-Sunday weeks, the first and last cut to the period, so they add up to its totals"""
    since, until = parse_ts(period.since), parse_ts(period.until)
    assert since is not None and until is not None
    monday = datetime.combine(since.date() - timedelta(days=since.weekday()), datetime.min.time(), tzinfo=since.tzinfo)
    spans: list[tuple[str, str, str]] = []
    while monday <= until:
        start, end = max(monday, since), min(monday + timedelta(weeks=1) - _TICK, until)
        spans.append((monday.date().isoformat(), _iso(start), _iso(end)))
        monday += timedelta(weeks=1)
    finished = [ticket.done_at for ticket in done if ticket.done_at]
    return [
        {"week": week, "from": start, "to": end,
         "finished": sum(1 for at in finished if start <= at <= end),
         "created": sum(1 for at in created if start <= at <= end)}
        for week, start, end in spans
    ]


def open_at_start(conn: sqlite3.Connection, ctx: ApiContext, board: Board, since: str, sizes: dict[str, Size]) -> int:
    """The board's work that was open when the period began: created by then and not in a done status"""
    work = {ticket.issue_key: ticket for ticket in board.work}
    categories = Categories(conn, ctx)
    then: dict[str, str] = {}
    for row in _rows(conn, _STATUS_AT_SQL, (ctx.project, since, since)):
        if row["issue_key"] in work:
            category = categories.for_issue(row)(row["then_status"], contract_stage(row["stage"]))
            then[row["issue_key"]] = category
    count = 0
    for key, ticket in work.items():
        size = sizes.get(key)
        if size is None or size.created_at is None or size.created_at > since:
            continue
        # No status history reaching back that far: open then unless it was finished by then.
        was_open = then[key] != "done" if key in then else ticket.done_at is None or ticket.done_at > since
        if was_open:
            count += 1
    return count


# When a rule's problem happened in Jira, as its evidence records it (a skipped stage's change, the start of work).
_HAPPENED_FIELDS = ("changed_at", "entered_at", "started_at")
_CONDITIONS_SQL = """
    SELECT severity, MIN(first_seen_at) AS seen, evidence_json
    FROM findings
    WHERE project_key = ? AND COALESCE(resolved_why, '') != 'ignored'
    GROUP BY rule_id, issue_key, evidence_key, severity
"""


def _happened(raw: str | None) -> str | None:
    try:
        evidence = json.loads(raw) if raw else {}
    except ValueError:
        return None
    if not isinstance(evidence, dict):
        return None
    for name in _HAPPENED_FIELDS:
        value = evidence.get(name)
        if isinstance(value, str):
            try:
                return to_iso(parse_ts(value))
            except (TypeError, ValueError, OverflowError):
                continue
    return None


def raised(conn: sqlite3.Connection, project: str, severity: str, current: Period, previous: Period,
           since: str | None) -> dict[str, Any]:
    """The breaches (or warnings) that happened in the period, and in the period before (the product owner's choice, 4 Dec 2026).

    Each by when its problem happened in Jira; one whose rule records no such moment by when it was first seen,
    and never one the first check found, which was already there.
    """
    moments = []
    for found_severity, seen, raw in conn.execute(_CONDITIONS_SQL, (project,)).fetchall():
        if found_severity != severity:
            continue
        when = _happened(raw)
        if when is None and seen and (since is None or seen > since):
            when = seen
        if when is not None:
            moments.append(when)
    return {"current": _within(moments, current), "previous": _within(moments, previous)}


def finding_totals(findings: list[Finding], current: Period, previous: Period, since: str | None) -> dict[str, Any]:
    sightings = [seen for seen in first_sightings(findings) if seen]
    fixed = [f.resolved_at for f in findings if f.resolved_at and f.resolved_why == FIXED]
    # Before the rules first ran there is nothing to compare with: every problem found then would look new.
    comparable = since is not None and since <= previous.since
    def total(moments: list[str]) -> dict[str, int | None]:
        return {"current": _within(moments, current), "previous": _within(moments, previous) if comparable else None}

    return {
        "fixed": total(fixed),
        "new": total(sightings),
        "open": open_at(findings, current.until),
        "open_at_start": open_at(findings, current.since),
        "open_breaches": open_at([f for f in findings if f.severity == "breach"], current.until),
    }
