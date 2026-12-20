"""
Exact money in the trading tables (schema v7).

``Money`` is the column type for every quantity, price, cash and P&L column
in storage/schema.py:

* **Postgres**: ``NUMERIC(20, 8)``, so the database stores the exact decimal.
* **SQLite**: has no decimal type, so it stays ``REAL``; every value is
  rounded to 8 decimal places on the way in, which removes binary drift like
  ``100.00000000000001``. Any 8-decimal value below ~10 million round-trips
  exactly through ``Decimal(str(x))``.

Values still come back as ``float`` so existing callers don't change. Sum
money with ``money_sum`` (Decimal) rather than ``sum()`` (float) wherever a
total is shown or compared, e.g. statements and cash checks.

Migration v7 converts existing databases: Postgres columns change type,
SQLite values are rounded in place. Row counts and per-column sums are
checked before commit, and SQLite files get a backup copy first.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Any

from loguru import logger
from sqlalchemy import Float, Numeric, inspect, text
from sqlalchemy.engine import Connection, Dialect, Engine
from sqlalchemy.types import TypeDecorator, TypeEngine

SCALE = 8
QUANTUM = Decimal(1).scaleb(-SCALE)          # 0.00000001
CENT = Decimal("0.01")
MONEY_VERSION = 7
PG_BACKUP_ENV = "TRADING_AI_V7_BACKUP_DONE"  # Postgres: confirm a backup exists


def to_decimal(value: Any, quantum: Decimal = QUANTUM) -> Decimal:
    """Exact decimal of a stored value: floats go through ``str`` (shortest repr)."""
    d = value if isinstance(value, Decimal) else Decimal(str(value))
    return d.quantize(quantum, rounding=ROUND_HALF_EVEN)


def money_sum(values: Iterable[Any], quantum: Decimal = QUANTUM) -> Decimal:
    """Exact total of money values (None skipped)."""
    return sum((to_decimal(v, quantum) for v in values if v is not None), Decimal(0))


class Money(TypeDecorator[float]):
    impl = Float(precision=53)
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> TypeEngine[Any]:
        if dialect.name == "postgresql":
            return dialect.type_descriptor(Numeric(20, SCALE, asdecimal=False))
        return dialect.type_descriptor(Float(precision=53))

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        if value is None:
            return None
        d = to_decimal(value)
        return d if dialect.name == "postgresql" else float(d)

    def process_result_value(self, value: Any, dialect: Dialect) -> float | None:
        return None if value is None else float(value)


# ── migration v7 ─────────────────────────────────────────────

def money_columns() -> dict[str, list[str]]:
    """table → Money columns, straight from storage/schema.py."""
    from trading_ai.storage import schema as s
    out: dict[str, list[str]] = {}
    for table in s.metadata.sorted_tables:
        cols = [c.name for c in table.columns if isinstance(c.type, Money)]
        if cols:
            out[table.name] = cols
    return out


def _totals(conn: Connection, table: str, cols: list[str]) -> tuple[int, list[float]]:
    sums = ", ".join(f"COALESCE(SUM({c}), 0)" for c in cols)
    row = conn.execute(text(f"SELECT COUNT(*), {sums} FROM {table}")).one()
    return int(row[0]), [float(x) for x in row[1:]]


def _v7_numeric_money(conn: Connection) -> None:
    pg = conn.dialect.name == "postgresql"
    existing = set(inspect(conn).get_table_names())
    for table, cols in money_columns().items():
        if table not in existing:
            continue
        before_n, before = _totals(conn, table, cols)
        for c in cols:
            if pg:
                conn.execute(text(f"ALTER TABLE {table} ALTER COLUMN {c} TYPE NUMERIC(20, {SCALE}) "
                                  f"USING ROUND({c}::numeric, {SCALE})"))
            else:
                conn.execute(text(f"UPDATE {table} SET {c} = ROUND({c}, {SCALE}) "
                                  f"WHERE {c} IS NOT NULL AND {c} != ROUND({c}, {SCALE})"))
        after_n, after = _totals(conn, table, cols)
        # Each row moves at most half a unit; float sums add their own error on big totals.
        per_rows = max(before_n, 1) * float(QUANTUM)
        drifted = any(abs(a - b) > per_rows + abs(b) * 1e-12
                      for a, b in zip(after, before, strict=True))
        if after_n != before_n or drifted:
            raise RuntimeError(f"schema v7: {table} changed during conversion "
                               f"(rows {before_n}→{after_n}, sums {before}→{after}); rolled back")
    logger.warning("Schema v7: money columns are exact (8 decimal places)")


def backup_before_v7(engine: Engine, current: int) -> Path | None:
    """
    Called by TradingStore before migrating a database below v7. SQLite files
    are copied with the online backup API to ``<db>.pre-v7-<utc>.bak``.
    Postgres needs ``TRADING_AI_V7_BACKUP_DONE=1`` once you have a backup
    (``python scripts/backup.py create``), so the conversion never runs on a
    database nobody can restore.
    """
    if current >= MONEY_VERSION:
        return None
    if engine.dialect.name == "postgresql":
        if os.environ.get(PG_BACKUP_ENV, "").strip() not in ("1", "true", "yes"):
            raise RuntimeError(
                f"Schema v{MONEY_VERSION} converts money columns to exact NUMERIC. Take a "
                f"backup first (python scripts/backup.py create), then set {PG_BACKUP_ENV}=1 "
                "and start again.")
        return None
    db = engine.url.database
    if engine.dialect.name != "sqlite" or not db or db == ":memory:" or not Path(db).exists():
        return None
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    dest = Path(f"{db}.pre-v{MONEY_VERSION}-{stamp}.bak")
    src = sqlite3.connect(db)
    try:
        out = sqlite3.connect(dest)
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()
    dest.chmod(0o600)
    logger.warning(f"Backed up {db} to {dest} before the schema v{MONEY_VERSION} upgrade")
    return dest
