"""
Schema step v3 (reserved for the strategy framework): ``strategy_id`` on
``orders`` and ``fills``, nullable, so every order and fill can be attributed
to the strategy that caused it. Rows written before v3 keep NULL.

Per the phase 2 plan the storage steward owns ``storage/migrations.py`` and
``SCHEMA_VERSION``; this module only provides the step. The steward adds::

    3: _v3_strategy_id,

to ``MIGRATIONS``, sets ``SCHEMA_VERSION = 3`` and declares the two columns
in ``storage/schema.py`` (``Column("strategy_id", String(64), index=True)``)
so fresh databases get them from ``create_all``.
"""

from __future__ import annotations

from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection

STRATEGY_ID_DDL = "VARCHAR(64)"


def _add_column_if_missing(conn: Connection, table: str, column: str, ddl_type: str) -> bool:
    insp = inspect(conn)
    if not insp.has_table(table):
        return False
    if column in {c["name"] for c in insp.get_columns(table)}:
        return False
    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}"))
    return True


def _v3_strategy_id(conn: Connection) -> None:
    """Add nullable ``strategy_id`` (+ index) to ``orders`` and ``fills``. Idempotent."""
    for table in ("orders", "fills"):
        _add_column_if_missing(conn, table, "strategy_id", STRATEGY_ID_DDL)
        if inspect(conn).has_table(table):
            conn.execute(text(
                f"CREATE INDEX IF NOT EXISTS ix_{table}_strategy_id ON {table} (strategy_id)"))
