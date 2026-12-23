"""
trading_ai.storage.schema
=========================
Database tables for the trading history, written with SQLAlchemy Core so the
same definitions work on SQLite (the default, one local file) and PostgreSQL
(set ``TRADING_AI_DATABASE_URL=postgresql+psycopg://...``).

Tables
------
runs              one row per ``trading-ai run`` session
orders            every order the engine submitted, updated as it fills
fills             each executed (partial) fill, derived from order updates
trades            closed round trips (entry → exit) with realised P&L
positions         the latest open positions per book (replaced on every sync)
balance_snapshots cash / equity over time, one row per engine cycle

A *book* is the set of orders whose fills belong together when working out
P&L. For the built-in paper broker, which starts from fresh capital every run,
the book is the run id. For a real broker account, the book is the account id,
so trades opened in one run and closed in the next still pair up.

Money columns use ``storage.money.Money`` (schema v7): exact NUMERIC(20, 8) on
Postgres, REAL rounded to 8 decimal places on SQLite. Values read back as
floats; total them with ``money.money_sum``.
"""

from __future__ import annotations

from sqlalchemy import (
    Column,
    DateTime,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
)

from trading_ai.storage.money import Money

SCHEMA_VERSION = 9  # bump together with a step in storage/migrations.py

metadata = MetaData()

_Money = Money()  # NUMERIC(20, 8) on Postgres, rounded REAL on SQLite (storage/money.py)


def _ts(name: str, nullable: bool = True, index: bool = False) -> Column:  # type: ignore[type-arg]
    return Column(name, DateTime(timezone=True), nullable=nullable, index=index)


schema_info = Table(
    "schema_info",
    metadata,
    Column("key", String(64), primary_key=True),
    Column("value", String(255), nullable=False),
)

runs = Table(
    "runs",
    metadata,
    Column("run_id", String(64), primary_key=True),
    Column("broker", String(32), nullable=False),
    Column("mode", String(16), nullable=False),          # paper | live
    Column("book", String(128), nullable=False),
    Column("symbols", Text, nullable=False, default=""),
    Column("initial_capital", _Money),
    _ts("started_at", nullable=False),
    _ts("stopped_at"),
)

orders = Table(
    "orders",
    metadata,
    Column("order_id", String(64), primary_key=True),
    Column("run_id", String(64), nullable=False, index=True),
    Column("book", String(128), nullable=False, index=True),
    Column("broker", String(32), nullable=False),
    Column("mode", String(16), nullable=False),
    Column("symbol", String(32), nullable=False, index=True),
    Column("side", String(8), nullable=False),
    Column("order_type", String(16), nullable=False),
    Column("quantity", _Money, nullable=False),
    Column("limit_price", _Money),
    Column("stop_price", _Money),
    Column("time_in_force", String(8)),
    Column("status", String(16), nullable=False, index=True),
    Column("filled_qty", _Money, nullable=False, default=0.0),
    Column("filled_price", _Money),
    Column("commission", _Money, nullable=False, default=0.0),
    Column("slippage", _Money, nullable=False, default=0.0),
    Column("signal_id", String(64)),
    Column("notes", Text, default=""),
    Column("client_id", String(128), index=True),   # idempotency key sent to the broker (v2)
    Column("strategy_id", String(64), index=True),  # which strategy placed it (v3)
    _ts("submitted_at"),
    _ts("filled_at"),
    _ts("created_at", nullable=False),
    _ts("updated_at", nullable=False),
)

fills = Table(
    "fills",
    metadata,
    Column("fill_id", String(96), primary_key=True),
    Column("order_id", String(64), nullable=False, index=True),
    Column("run_id", String(64), nullable=False),
    Column("book", String(128), nullable=False),
    Column("broker", String(32), nullable=False),
    Column("symbol", String(32), nullable=False),
    Column("side", String(8), nullable=False),
    Column("quantity", _Money, nullable=False),
    Column("price", _Money, nullable=False),
    Column("commission", _Money, nullable=False, default=0.0),
    Column("strategy_id", String(64), index=True),  # (v3)
    _ts("timestamp", nullable=False),
    Index("ix_fills_book_ts", "book", "timestamp"),
)

trades = Table(
    "trades",
    metadata,
    Column("trade_id", String(96), primary_key=True),
    Column("run_id", String(64), nullable=False),
    Column("book", String(128), nullable=False, index=True),
    Column("broker", String(32), nullable=False),
    Column("mode", String(16), nullable=False),
    Column("symbol", String(32), nullable=False, index=True),
    Column("side", String(8), nullable=False),           # side of the ENTRY (buy = long)
    Column("quantity", _Money, nullable=False),
    Column("entry_price", _Money, nullable=False),
    Column("exit_price", _Money, nullable=False),
    _ts("entry_time", nullable=False),
    _ts("exit_time", nullable=False, index=True),
    Column("commission", _Money, nullable=False, default=0.0),
    Column("slippage", _Money, nullable=False, default=0.0),
    Column("gross_pnl", _Money, nullable=False),
    Column("net_pnl", _Money, nullable=False),
    Column("signal_id", String(64)),
    Column("exit_order_id", String(64)),
    Column("notes", Text, default=""),
)

positions = Table(
    "positions",
    metadata,
    Column("book", String(128), primary_key=True),
    Column("symbol", String(32), primary_key=True),
    Column("broker", String(32), nullable=False),
    Column("side", String(8), nullable=False),
    Column("quantity", _Money, nullable=False),
    Column("avg_entry_price", _Money, nullable=False),
    Column("last_price", _Money),
    Column("market_value", _Money),
    Column("unrealised_pnl", _Money),
    _ts("opened_at"),
    _ts("updated_at", nullable=False),
)

balance_snapshots = Table(
    "balance_snapshots",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("run_id", String(64), nullable=False),
    Column("book", String(128), nullable=False),
    Column("broker", String(32), nullable=False),
    Column("account_id", String(128)),
    _ts("timestamp", nullable=False),
    Column("cash", _Money, nullable=False),
    Column("equity", _Money, nullable=False),
    Column("buying_power", _Money),
    Column("currency", String(8), default="USD"),
    Column("unrealised_pnl", _Money),
    Column("open_positions", Integer, nullable=False, default=0),
    Index("ix_balance_book_ts", "book", "timestamp"),
)

# Money the account earned without trading: interest on idle cash and dividends (v9).
income = Table(
    "income",
    metadata,
    Column("income_id", String(64), primary_key=True),
    Column("run_id", String(64), nullable=False),
    Column("book", String(128), nullable=False),
    Column("source", String(16), nullable=False),        # interest | dividend
    Column("amount", _Money, nullable=False),            # negative: the sweep's costs
    _ts("timestamp", nullable=False),
    Index("ix_income_book_ts", "book", "timestamp"),
)
