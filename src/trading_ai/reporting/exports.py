"""
Raw data exports: ``trades``, ``fills``, ``orders``, ``balances``, ``transfers``,
``audit`` and ``events`` as CSV or JSON Lines, between two instants.

``iter_export`` yields text chunks and reads the database in batches, so it
can back a streamed HTTP response (``GET /api/v1/exports/{kind}.csv``) as well
as the CLI. Secrets never leave: transfer confirmation hashes and idempotency
keys are left out.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterator
from datetime import datetime
from typing import Any

from sqlalchemy import Table, inspect, select
from sqlalchemy.engine import Engine

from trading_ai.reporting.render import cell
from trading_ai.reporting.sources import utc
from trading_ai.storage import schema as s

FORMATS = ("csv", "jsonl")
_BATCH = 1000
_EXCLUDE = {"challenge_hash", "challenge_expires_at", "idempotency_key"}


def _tables() -> dict[str, tuple[Table, str, str | None]]:
    """kind → (table, time column, book column or None)."""
    from trading_ai.funding import schema as fs
    from trading_ai.storage.events import events
    return {
        "trades": (s.trades, "exit_time", "book"),
        "fills": (s.fills, "timestamp", "book"),
        "orders": (s.orders, "created_at", "book"),
        "balances": (s.balance_snapshots, "timestamp", "book"),
        "income": (s.income, "timestamp", "book"),
        "transfers": (fs.transfers, "created_at", None),
        "audit": (fs.audit_log, "at", None),
        "events": (events, "at", "book"),
    }


KINDS = tuple(_tables())


def columns(kind: str) -> list[str]:
    table = _tables()[kind][0]
    return [c.name for c in table.columns if c.name not in _EXCLUDE]


def iter_rows(engine: Engine, kind: str, start: datetime | None = None,
              end: datetime | None = None, book: str | None = None) -> Iterator[dict[str, Any]]:
    """Rows oldest first; ``start`` inclusive, ``end`` exclusive."""
    if kind not in _tables():
        raise ValueError(f"unknown export {kind!r}; choose from {', '.join(KINDS)}")
    table, ts_col, book_col = _tables()[kind]
    with engine.connect() as conn:
        if not inspect(conn).has_table(table.name):
            return
    cols = [table.c[name] for name in columns(kind)]
    ts = table.c[ts_col]
    stmt = select(*cols)
    if start is not None:
        stmt = stmt.where(ts >= start)
    if end is not None:
        stmt = stmt.where(ts < end)
    if book is not None and book_col is not None:
        stmt = stmt.where(table.c[book_col] == book)
    pk = list(table.primary_key.columns)
    stmt = stmt.order_by(ts, *pk)
    with engine.connect() as conn:
        result = conn.execution_options(stream_results=True, yield_per=_BATCH).execute(stmt)
        for row in result.mappings():
            yield {k: (utc(v) if isinstance(v, datetime) else v) for k, v in row.items()}


def _json_default(v: Any) -> Any:
    if isinstance(v, datetime):
        return v.isoformat()
    return str(v)


def iter_export(engine: Engine, kind: str, start: datetime | None = None,
                end: datetime | None = None, fmt: str = "csv",
                book: str | None = None) -> Iterator[str]:
    """Text chunks of the export (a header first for CSV). Bad arguments raise
    ``ValueError`` here, before the first chunk, so an API can answer 400."""
    if fmt not in FORMATS:
        raise ValueError(f"format must be one of {', '.join(FORMATS)}")
    if kind not in _tables():
        raise ValueError(f"unknown export {kind!r}; choose from {', '.join(KINDS)}")
    return _chunks(iter_rows(engine, kind, start, end, book), kind, fmt)


def _chunks(rows: Iterator[dict[str, Any]], kind: str, fmt: str) -> Iterator[str]:
    if fmt == "jsonl":
        for r in rows:
            yield json.dumps(r, default=_json_default, separators=(",", ":")) + "\n"
        return
    names = columns(kind)
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(names)
    for n, r in enumerate(rows, start=1):
        w.writerow([_csv_value(r[c]) for c in names])
        if n % _BATCH == 0:
            yield buf.getvalue()
            buf.seek(0)
            buf.truncate()
    yield buf.getvalue()


def _csv_value(v: Any) -> str:
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, float):
        return repr(v)
    return cell(v)
