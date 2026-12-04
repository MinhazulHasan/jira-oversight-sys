from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from oversight.api.aggregates import catalog_context
from oversight.api.deps import PROJECT_PARAM, ApiContext, get_ctx, read_conn
from oversight.api.meta import build_meta
from oversight.api.people import person
from oversight.api.routes.overview import status_mix
from oversight.api.timelines import contract_stage, key_number, num, ts
from oversight.ask.catalog import _rows, _type_exclusion
from oversight.timeutil import to_iso

router = APIRouter()

# The groups the Overview's "Where work sits now" line counts, by the status categories in each.
GROUPS: dict[str, tuple[str, ...]] = {
    "open": ("new", "indeterminate"),
    "not_started": ("new",),
    "in_progress": ("indeterminate",),
}
NO_STATUS = "(no status)"  # status_mix's name for work with none
PAGE_SIZE = 50
MAX_PAGE_SIZE = 200
MAX_STATUS = 120
_PARAMETERS = frozenset({PROJECT_PARAM, "status", "group", "page", "page_size"})
# The board's work as "Where work sits now" counts it: created by now, the types the rules leave out left out.
_TICKETS_SQL = """
    SELECT i.issue_key, i.summary, i.issue_type, i.status, i.assignee_id, a.display_name, a.avatar_hash,
           m.status_age_h,
           (SELECT si.entered_at FROM status_intervals AS si WHERE si.issue_key = i.issue_key
            ORDER BY si.seq DESC LIMIT 1) AS status_since
    FROM issues AS i
    LEFT JOIN people AS a ON a.account_id = i.assignee_id
    LEFT JOIN issue_metrics AS m ON m.issue_key = i.issue_key
    WHERE i.project_key = ? AND (i.created_at IS NULL OR i.created_at <= ?){exclusion}
"""


@dataclass(frozen=True)
class IssuesQuery:
    status: str | None
    group: str | None
    page: int
    page_size: int


def _problem(name: str, message: str, kind: str = "value_error") -> dict[str, Any]:
    return {"loc": ["query", name], "msg": message, "type": kind}


def issues_query(request: Request) -> IssuesQuery:
    """One status or one group, and the page: a 422 naming every problem otherwise"""
    query = request.query_params
    problems: list[dict[str, Any]] = []
    for name in dict.fromkeys(query.keys()):
        if name not in _PARAMETERS:
            problems.append(_problem(name, "is not a parameter of this endpoint", "unknown"))
        elif len(query.getlist(name)) > 1:
            problems.append(_problem(name, "may be given only once", "repeated"))
    status, group = query.get("status"), query.get("group")
    if (status is None) == (group is None):
        problems.append(_problem("status", "give a status or a group, not both"))
    if status is not None and not 0 < len(status) <= MAX_STATUS:
        problems.append(_problem("status", f"must be 1 to {MAX_STATUS} characters"))
    if group is not None and group not in GROUPS:
        problems.append(_problem("group", f"must be {', '.join(GROUPS)}"))
    page, size = query.get("page", "1"), query.get("page_size", str(PAGE_SIZE))
    if not (page.isdigit() and int(page) >= 1):
        problems.append(_problem("page", "must be a whole number from 1"))
    if not (size.isdigit() and 1 <= int(size) <= MAX_PAGE_SIZE):
        problems.append(_problem("page_size", f"must be 1 to {MAX_PAGE_SIZE}"))
    if problems:
        raise HTTPException(422, problems)
    return IssuesQuery(status=status, group=group, page=int(page), page_size=int(size))


@router.get("/issues")
def list_issues(
    query: IssuesQuery = Depends(issues_query),
    ctx: ApiContext = Depends(get_ctx),
    conn: sqlite3.Connection = Depends(read_conn),
) -> dict[str, Any]:
    now = ctx.now()
    catalog = catalog_context(conn, ctx, now)
    mix = status_mix(conn, catalog)
    category_of = {row["status"]: row["status_category"] for row in mix}
    exclusion, excluded = _type_exclusion(catalog, "i")
    rows = _rows(conn, _TICKETS_SQL.format(exclusion=exclusion), (ctx.project, to_iso(now), *excluded))

    def status_name(row: sqlite3.Row) -> str:
        return str(row["status"]) if row["status"] else NO_STATUS

    if query.status is not None:
        chosen = [row for row in rows if status_name(row) == query.status]
        finished = category_of.get(query.status) == "done"
    else:
        wanted = GROUPS[query.group or ""]
        chosen = [row for row in rows if category_of.get(status_name(row)) in wanted]
        finished = False
    # Longest waiting first while open; the latest finished first among done work.
    chosen.sort(key=lambda row: (key_number(row["issue_key"]) or 0, row["issue_key"]))
    dated = [row for row in chosen if ts(row["status_since"])]
    undated = [row for row in chosen if not ts(row["status_since"])]
    dated.sort(key=lambda row: ts(row["status_since"]) or "", reverse=finished)
    ordered = dated + undated
    start = (query.page - 1) * query.page_size
    page = ordered[start:start + query.page_size]
    return {
        "meta": build_meta(conn, ctx),
        "status": query.status,
        "group": query.group,
        "total": len(ordered),
        "page": query.page,
        "page_size": query.page_size,
        "items": [_item(row, ctx, category_of) for row in page],
    }


def _item(row: sqlite3.Row, ctx: ApiContext, category_of: dict[str, str]) -> dict[str, Any]:
    status = str(row["status"]) if row["status"] else NO_STATUS
    hours = num(row["status_age_h"])
    return {
        "key": row["issue_key"],
        "summary": row["summary"] or None,
        "issue_type": row["issue_type"] or None,
        "status": status,
        "stage": contract_stage(ctx.process.stage_of(ctx.project, row["status"])),
        "status_category": category_of.get(status),
        "assignee": person(row["assignee_id"], row["display_name"], row["avatar_hash"]),
        "status_since": ts(row["status_since"]),
        "status_hours": round(hours, 1) if hours is not None and hours >= 0 else None,
        "url": ctx.jira_url(row["issue_key"]),
    }
