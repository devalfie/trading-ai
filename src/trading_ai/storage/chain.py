"""
Tamper-evident hash chains for append-only tables (``events``, ``audit_log``).

Each row stores ``prev_hash`` (the previous row's ``hash``) and
``hash = sha256(prev_hash + canonical(row))``. Editing, deleting or reordering
any row breaks every link after it, and ``verify_rows`` says where.

What it cannot catch on its own: someone deleting the *newest* rows (the
chain is still valid, just shorter). ``ChainReport.head`` is the latest
hash; keeping a copy of it elsewhere (a backup, a phone alert) closes that.

Rows written before the chain existed have no hash. They are reported as
``legacy`` and skipped, but once the chain starts every later row must be
hashed.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection, Engine

GENESIS = "0" * 64

# Serialises "read last hash, insert next row" inside one process. Across
# processes the single-instance lease (runtime/lease.py) and, on Postgres,
# a transaction advisory lock keep writers apart.
_WRITE_LOCK = threading.RLock()


def _norm(value: Any) -> Any:
    if isinstance(value, datetime):
        ts = value if value.tzinfo else value.replace(tzinfo=UTC)
        return ts.astimezone(UTC).isoformat(timespec="microseconds")
    return value


def canonical(fields: Mapping[str, Any]) -> bytes:
    """Stable bytes for a row: sorted keys, UTC ISO timestamps, no whitespace."""
    return json.dumps({k: _norm(v) for k, v in fields.items()}, sort_keys=True,
                      separators=(",", ":"), default=str).encode()


def link_hash(prev_hash: str, fields: Mapping[str, Any]) -> str:
    return hashlib.sha256(prev_hash.encode() + b"\n" + canonical(fields)).hexdigest()


@dataclass(frozen=True)
class ChainReport:
    ok: bool
    checked: int                 # hashed rows verified
    legacy: int = 0              # rows from before the chain started
    head: str | None = None      # newest hash; store it elsewhere to detect tail deletion
    bad_id: Any = None           # first row that failed
    reason: str = ""

    def summary(self) -> str:
        if self.ok:
            extra = f", {self.legacy} older unchained rows" if self.legacy else ""
            return f"OK: {self.checked} rows verified{extra}; head {self.head or '-'}"
        return f"BROKEN at row {self.bad_id}: {self.reason} ({self.checked} rows verified before it)"


def verify_rows(rows: Iterable[Mapping[Any, Any]], hashed_fields: tuple[str, ...],
                id_field: str = "id") -> ChainReport:
    """Check rows given oldest first. ``hashed_fields`` must match what the writer hashed."""
    prev = GENESIS
    checked = legacy = 0
    started = False
    for row in rows:
        rid = row[id_field]
        if row.get("hash") is None:
            if started:
                return ChainReport(False, checked, legacy, prev, rid, "row has no hash after the chain began")
            legacy += 1
            continue
        started = True
        if row.get("prev_hash") != prev:
            return ChainReport(False, checked, legacy, prev, rid,
                               "prev_hash doesn't match the row before (row removed or reordered)")
        expected = link_hash(prev, {f: row.get(f) for f in hashed_fields})
        if row["hash"] != expected:
            return ChainReport(False, checked, legacy, prev, rid, "contents changed after writing")
        prev = row["hash"]
        checked += 1
    return ChainReport(True, checked, legacy, prev if started else None)


def pg_xact_lock(conn: Connection, name: str) -> None:
    """On Postgres, hold a transaction-scoped advisory lock so writers in other processes queue."""
    if conn.dialect.name == "postgresql":
        key = int.from_bytes(hashlib.sha256(f"trading-ai:chain:{name}".encode()).digest()[:8],
                             "big", signed=True)
        conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": key})


def write_lock() -> threading.RLock:
    return _WRITE_LOCK


# ── audit_log chain (schema v4) ─────────────────────────────

AUDIT_HASHED_FIELDS = ("id", "at", "actor", "action", "target", "result", "detail")


def _add_column_if_table(conn: Connection, table: str, column: str, ddl_type: str) -> None:
    insp = inspect(conn)
    if not insp.has_table(table):
        return   # funding store creates it later, already with the column
    if column not in {c["name"] for c in insp.get_columns(table)}:
        conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}"))


def _v4_audit_hash_chain(conn: Connection) -> None:
    """Schema v4: audit_log.prev_hash, audit_log.hash (skips a missing table)."""
    _add_column_if_table(conn, "audit_log", "prev_hash", "VARCHAR(64)")
    _add_column_if_table(conn, "audit_log", "hash", "VARCHAR(64)")


def ensure_audit_chain_columns(engine: Engine) -> None:
    """Idempotent v4 step for the funding store's own start-up, so audit writes
    work on an old database even before the trading store's migration runs."""
    with engine.begin() as conn:
        _v4_audit_hash_chain(conn)


def verify_audit_log(engine: Engine) -> ChainReport:
    with engine.connect() as conn:
        if not inspect(conn).has_table("audit_log"):
            return ChainReport(True, 0)
        from trading_ai.funding.schema import audit_log  # typed columns: `at` reads as datetime
        rows = conn.execute(audit_log.select().order_by(audit_log.c.id)).mappings().all()
    return verify_rows(rows, AUDIT_HASHED_FIELDS)
