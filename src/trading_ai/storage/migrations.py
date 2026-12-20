"""
Versioned schema migrations for the trading-history database.

Small and dependency-free on purpose: each step is a function that brings
the schema from version N-1 to N using plain DDL that works on SQLite and
PostgreSQL. ``TradingStore`` runs pending steps at start-up inside one
transaction and records the new version in ``schema_info``.

To change the schema:
  1. edit storage/schema.py (new databases get it from create_all),
  2. bump SCHEMA_VERSION,
  3. add a step here that upgrades existing databases to that version.
"""

from __future__ import annotations

from collections.abc import Callable

from loguru import logger
from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection


def _add_column(conn: Connection, table: str, column: str, ddl_type: str) -> None:
    cols = {c["name"] for c in inspect(conn).get_columns(table)}
    if column not in cols:  # create_all on a fresh DB already has it
        conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}"))


def _v2_order_client_id(conn: Connection) -> None:
    _add_column(conn, "orders", "client_id", "VARCHAR(128)")
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_orders_client_id ON orders (client_id)"))


# version → step that upgrades (version - 1) → version
MIGRATIONS: dict[int, Callable[[Connection], None]] = {
    2: _v2_order_client_id,
}


def migrate(conn: Connection, current: int, target: int) -> int:
    """Apply steps current+1..target. Returns the version reached."""
    for version in range(current + 1, target + 1):
        step = MIGRATIONS.get(version)
        if step is None:
            raise RuntimeError(f"no migration step to schema v{version}")
        logger.warning(f"Migrating trading database to schema v{version} ({step.__name__})")
        step(conn)
    return target
