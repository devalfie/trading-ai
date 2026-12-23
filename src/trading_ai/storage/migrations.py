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
def _v3(conn: Connection) -> None:
    from trading_ai.strategies.migration import _v3_strategy_id
    _v3_strategy_id(conn)


def _v4(conn: Connection) -> None:
    from trading_ai.storage.chain import _v4_audit_hash_chain
    _v4_audit_hash_chain(conn)


def _v5(conn: Connection) -> None:
    from trading_ai.funding.matcher import _v5_transfer_match
    _v5_transfer_match(conn)


def _v6(conn: Connection) -> None:
    from trading_ai.funding.books import _v6_funding_book
    _v6_funding_book(conn)


def _v7(conn: Connection) -> None:
    from trading_ai.storage.money import _v7_numeric_money
    _v7_numeric_money(conn)


def _v8(conn: Connection) -> None:
    from trading_ai.governance.store import _v8_governance
    _v8_governance(conn)


def _v9_income(conn: Connection) -> None:
    from trading_ai.storage.schema import income
    income.create(conn, checkfirst=True)


MIGRATIONS: dict[int, Callable[[Connection], None]] = {
    2: _v2_order_client_id,
    3: _v3,   # orders/fills.strategy_id (strategies/migration.py)
    4: _v4,   # audit_log hash chain (storage/chain.py)
    5: _v5,   # transfers.settled_by / matched_activity_id (funding/matcher.py)
    6: _v6,   # funding_transfers/funding_ledger.book + backfill (funding/books.py)
    7: _v7,   # exact money columns, backup first (storage/money.py)
    8: _v8,   # strategy promotion stages, requests, history (governance/store.py)
    9: _v9_income,   # interest and dividends, apart from trading results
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
