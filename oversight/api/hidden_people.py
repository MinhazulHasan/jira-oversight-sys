from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, TypeVar

from fastapi import HTTPException, Request

from oversight.api.access_log import Viewer
from oversight.api.deps import LEVEL_PARAM, LEVELS, PROJECT_PARAM, ApiContext, ApiError, people_level_only
from oversight.api.meta import build_meta
from oversight.api.people import PERSON_ID
from oversight.api.rule_settings import _writer, snapshot
from oversight.logs import get_logger
from oversight.timeutil import to_iso

log = get_logger("api")

INVALID = "hidden_invalid"
BUSY = "hidden_busy"
BUSY_DETAIL = "The board is being updated right now, so the change could not be saved. Try again in a moment."
BODY_LIMIT = 16 * 1024  # bytes: two lists of person ids
MAX_CHANGES = 200  # people in one change, each list
_PARAMETERS = frozenset({PROJECT_PARAM, LEVEL_PARAM})
_KEYS = frozenset({"hide", "show"})
_HIDDEN_SQL = "SELECT person_id, hidden_by, hidden_at FROM hidden_people WHERE project_key = ?"

Row = TypeVar("Row", bound=Mapping[str, Any])


@dataclass(frozen=True)
class HiddenRequest:
    hide: tuple[str, ...]
    show: tuple[str, ...]


def hidden_query(request: Request) -> str:
    """The level asked at, the parameters checked: a 422 naming every problem, then 403 below people level"""
    query = request.query_params
    problems: list[dict[str, Any]] = []
    for name in dict.fromkeys(query.keys()):
        if name not in _PARAMETERS:
            problems.append({"loc": ["query", name], "msg": "is not a parameter of this endpoint", "type": "unknown"})
        elif len(query.getlist(name)) > 1:
            problems.append({"loc": ["query", name], "msg": "may be given only once", "type": "repeated"})
    level = query.get(LEVEL_PARAM, "team")
    if level not in LEVELS:
        problems.append({"loc": ["query", LEVEL_PARAM], "msg": "must be team or people", "type": "value_error"})
    if problems:
        raise HTTPException(422, problems)
    # Least privilege first: below people level nothing is read, the body included.
    people_level_only(level, "hidden people")
    return level


def hidden_ids(conn: sqlite3.Connection, project: str) -> frozenset[str]:
    """The person ids an admin has hidden on the board"""
    try:
        return frozenset(row[0] for row in conn.execute(_HIDDEN_SQL, (project,)).fetchall())
    except sqlite3.OperationalError:  # a snapshot from before the table: no one is hidden
        return frozenset()


def shown(rows: Iterable[Row], hidden: frozenset[str]) -> list[Row]:
    """The rows whose person is not hidden; a row for no one (the unassigned tickets) always stays"""
    return [row for row in rows if not (row.get("person") and row["person"]["id"] in hidden)]


def invalid(problems: list[tuple[str, str]]) -> ApiError:
    return ApiError(422, INVALID, " ".join(dict.fromkeys(message for _name, message in problems)),
                    extra={"errors": [{"field": name, "message": message} for name, message in problems]})


async def hidden_json(request: Request) -> bytes:
    """The request's body, at most BODY_LIMIT bytes: a larger one is refused before it is read whole."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > BODY_LIMIT:
        raise invalid([("body", "The request body is larger than 16 KB.")])
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > BODY_LIMIT:
            raise invalid([("body", "The request body is larger than 16 KB.")])
    return bytes(body)


def parse_hidden(raw: bytes) -> HiddenRequest:
    """Who to hide and who to show again: two lists of person ids, no one in both"""
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        body = None
    if not isinstance(body, dict):
        raise invalid([("body", "The request body must be a JSON object.")])
    problems = [(str(name)[:40], f"{str(name)[:40]} is not something this request takes.")
                for name in sorted(set(body) - _KEYS)]
    lists: dict[str, tuple[str, ...]] = {}
    for name in sorted(_KEYS):
        value = body.get(name, [])
        if not isinstance(value, list) or not all(isinstance(one, str) and PERSON_ID.fullmatch(one) for one in value):
            problems.append((name, f"{name} must be a list of person ids."))
        elif len(value) > MAX_CHANGES:
            problems.append((name, f"{name} names more than {MAX_CHANGES} people."))
        elif len(set(value)) != len(value):
            problems.append((name, f"{name} names someone twice."))
        else:
            lists[name] = tuple(value)
    if not problems and set(lists["hide"]) & set(lists["show"]):
        problems.append(("show", "No one can be hidden and shown at once."))
    if problems:
        raise invalid(problems)
    return HiddenRequest(hide=lists["hide"], show=lists["show"])


def hidden_body(conn: sqlite3.Connection, ctx: ApiContext) -> dict[str, Any]:
    """The board's people, each hidden or not: those its tickets are assigned to or count for, and anyone hidden"""
    from oversight.api.routes.people import board_tickets, directory_rows

    with snapshot(conn):
        tickets = board_tickets(conn, ctx)
        entries = directory_rows(conn, ctx, tickets)
        try:
            hidden = {row["person_id"]: row for row in conn.execute(_HIDDEN_SQL, (ctx.project,)).fetchall()}
        except sqlite3.OperationalError:
            hidden = {}
        meta = build_meta(conn, ctx)
    assigned = {ticket.person["id"] for ticket in tickets if ticket.person is not None}
    # Someone Jira only lets the board's tickets be assigned to is not one of its people; someone hidden stays listed,
    # so they can be shown again.
    on_board = [entry for entry in entries
                if entry["tickets"] > 0 or entry["person"]["id"] in assigned or entry["person"]["id"] in hidden]
    people = []
    for entry in on_board:
        row = hidden.get(entry["person"]["id"])
        people.append({
            "person": entry["person"],
            "tickets": entry["tickets"],
            "hidden": row is not None,
            "hidden_by": row["hidden_by"] if row is not None else None,
            "hidden_at": row["hidden_at"] if row is not None else None,
        })
    return {"meta": meta, "people": people}


def save_hidden(conn: sqlite3.Connection, ctx: ApiContext, asked: HiddenRequest, viewer: Viewer) -> None:
    """Hide and show people on the board: only someone on it can be hidden; showing anyone is always allowed"""
    from oversight.api.routes.people import directory_rows

    on_board = {entry["person"]["id"] for entry in directory_rows(conn, ctx)}
    strangers = [person for person in asked.hide if person not in on_board]
    if strangers:
        raise invalid([("hide", "Only someone on this board can be hidden from it.")])
    at = to_iso(ctx.now()) or ""
    store = _writer(ctx.db_path)
    try:
        with store.transaction():
            store.conn.executemany(
                "INSERT OR IGNORE INTO hidden_people (project_key, person_id, hidden_by, hidden_at) VALUES (?, ?, ?, ?)",
                [(ctx.project, person, viewer.name, at) for person in asked.hide],
            )
            store.conn.executemany(
                "DELETE FROM hidden_people WHERE project_key = ? AND person_id = ?",
                [(ctx.project, person) for person in asked.show],
            )
    except sqlite3.OperationalError as exc:
        if str(getattr(exc, "sqlite_errorname", "")).startswith(("SQLITE_BUSY", "SQLITE_LOCKED")):
            log.warning("hidden_people_busy", project=ctx.project)
            raise ApiError(503, BUSY, BUSY_DETAIL) from None
        raise
    finally:
        store.close()
    log.info("hidden_people_saved", project=ctx.project, hidden=len(asked.hide), shown=len(asked.show))
