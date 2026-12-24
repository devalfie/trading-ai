"""
Health checks read from the trading database: has trading been stopped, and is
the forward record still being written.

Each is alerted once when it happens. A phone that was off, or one message
missed among others, then leaves months of "still alive" messages that look
healthy while nothing trades and nothing is recorded. These checks put both in
that daily message. Read-only: the database is never created or changed.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta

from trading_ai.runtime.calendar import NEW_YORK, MarketCalendar
from trading_ai.runtime.health import OK, UNKNOWN, WARN, Check, sqlite_path

LATE_SESSIONS = 3       # fewer is a weekend offline, which the hourly retry covers


def _sessions_between(after: date, now: datetime, calendar: MarketCalendar) -> int:
    """Closed NYSE sessions dated later than ``after``."""
    count, day = 0, after
    while day < now.astimezone(NEW_YORK).date():
        day += timedelta(days=1)
        session = calendar.session_on(day)
        if session is not None and session.close <= now:
            count += 1
    return count


def _trading(con: sqlite3.Connection) -> Check:
    row = con.execute(
        "SELECT s.paused, s.halted, s.reason, s.updated_at FROM engine_state s "
        "WHERE s.book = (SELECT book FROM runs ORDER BY started_at DESC LIMIT 1)").fetchone()
    if row is None or not (row[0] or row[1]):
        return Check("trading", OK, "not paused")
    word = "halted" if row[1] else "paused"
    return Check("trading", WARN, f"{word} since {str(row[3])[:10]}, no new orders until "
                                  f"you resume: {str(row[2] or 'no reason saved')[:150]}")


def _forward(con: sqlite3.Connection, now: datetime, calendar: MarketCalendar) -> Check:
    name = "forward record"
    if os.environ.get("TRADING_AI_DATA_PROVIDER", "").lower() == "synthetic":
        return Check(name, UNKNOWN, "not kept for invented prices")
    newest = None
    if con.execute("SELECT 1 FROM sqlite_master WHERE name = 'audit_log'").fetchone():
        newest = con.execute(
            "SELECT MAX(target) FROM audit_log WHERE action = 'forward.day'").fetchone()[0]
    if newest is None:
        first = con.execute("SELECT MIN(started_at) FROM runs").fetchone()[0]
        if first is None:
            return Check(name, UNKNOWN, "the engine has not run yet")
        since, what = date.fromisoformat(first[:10]), "never written"
    else:
        since, what = date.fromisoformat(newest), f"last day written is {newest}"
    missed = _sessions_between(since, now, calendar)
    return Check(name, WARN if missed >= LATE_SESSIONS else OK,
                 f"{what}, {missed} trading day(s) since")


def checks(database_url: str, now: datetime | None = None,
           calendar: MarketCalendar | None = None) -> list[Check]:
    now = now or datetime.now(UTC)
    calendar = calendar or MarketCalendar()
    names = ("trading", "forward record")
    db = sqlite_path(database_url)
    if db is None or not db.exists():
        return [Check(n, UNKNOWN, "no local SQLite database") for n in names]
    out = []
    uri = db.resolve().as_uri() + "?mode=ro"
    for name, step in zip(names, (_trading, lambda c: _forward(c, now, calendar)), strict=True):
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=30)) as con:
                out.append(step(con))
        except (sqlite3.Error, ValueError) as exc:  # a table not created yet
            out.append(Check(name, UNKNOWN, f"not readable: {type(exc).__name__}"))
    return out
