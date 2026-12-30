"""
trading_ai.storage.store
========================
``TradingStore`` — the only class that talks to the database.

It writes orders, fills, trades, positions and balance snapshots, and reads
them back as plain dicts (ready for JSON, a dashboard, or a future mobile API).

Usage
-----
    store = TradingStore("sqlite:///data/trading.db")   # or a postgresql+psycopg:// URL
    store.record_balance(...)
    store.recent_trades(limit=20)
"""

from __future__ import annotations

import os
import sqlite3
import uuid
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from loguru import logger
from sqlalchemy import (
    Table,
    case,
    create_engine,
    delete,
    desc,
    event,
    func,
    insert,
    select,
    update,
)
from sqlalchemy.engine import Connection, Engine, make_url

from trading_ai.core.models import OrderSide, Trade
from trading_ai.storage import schema as s
from trading_ai.storage.integrity import DatabaseDamagedError, refuse_damaged, sqlite_file, vanished
from trading_ai.storage.migrations import migrate

DEFAULT_DATABASE_URL = "sqlite:///data/trading.db"
DATABASE_URL_ENV = "TRADING_AI_DATABASE_URL"
BACKUP_DIR_ENV = "TRADING_AI_BACKUP_DIR"

FINAL_ORDER_STATUSES = ("filled", "cancelled", "rejected", "expired")

SQLITE_BUSY_TIMEOUT_MS = 30_000


def _configure_sqlite(dbapi_connection: Any, _record: Any) -> None:
    """WAL lets readers and the writer work at once; the timeout makes a second
    writer wait instead of failing with "database is locked"."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
        cursor.execute("PRAGMA journal_mode=WAL")
    except sqlite3.OperationalError as exc:
        # Switching modes needs the file to itself; a later connection retries.
        logger.warning(f"Could not switch SQLite to WAL mode: {exc}")
    finally:
        cursor.close()


def resolve_database_url(url: str | None = None) -> str:
    """Explicit URL, else ``TRADING_AI_DATABASE_URL``, else the local SQLite file."""
    return url or os.environ.get(DATABASE_URL_ENV) or DEFAULT_DATABASE_URL


def lost_database(url: str) -> str | None:
    """
    Whether the file behind ``url`` is gone although it was backed up. Only for the
    configured database: the backups say nothing about any other file.
    """
    path, configured = sqlite_file(url), sqlite_file(resolve_database_url())
    if path is None or configured is None or path.resolve() != configured.resolve():
        return None
    return vanished(path, Path(os.environ.get(BACKUP_DIR_ENV) or "data/backups"))


def refuse_unusable(url: str) -> None:
    """
    Raise ``DatabaseDamagedError`` if the database is damaged or was lost. Everything that
    may create or write the trading database calls this first: one command making a
    new file would make a lost account look like a healthy empty one.
    """
    refuse_damaged(url)
    lost = lost_database(url)
    if lost:
        raise DatabaseDamagedError(f"{sqlite_file(url)}: {lost}. Restore one, or run "
                                   "`trading-ai db new` to start with a new account")


def utc(ts: datetime | None) -> datetime | None:
    """Normalise to timezone-aware UTC. Naive values are assumed to already be UTC."""
    if ts is None:
        return None
    if ts.tzinfo is None:
        return ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC)


def _now() -> datetime:
    return datetime.now(UTC)


class TradingStore:
    """Persistence for trading history. Thread-safe: each call uses its own connection."""

    def __init__(self, url: str | None = None, echo: bool = False, *,
                 start_fresh: bool = False) -> None:
        """``start_fresh``: create the database even if an earlier one was backed up."""
        self.url = resolve_database_url(url)
        parsed = make_url(self.url)
        kwargs: dict[str, Any] = {"echo": echo, "future": True}

        if parsed.get_backend_name() == "sqlite":
            db = parsed.database
            if db and db != ":memory:":
                Path(db).parent.mkdir(parents=True, exist_ok=True)
            # Engine loop and dashboard thread may share the store.
            kwargs["connect_args"] = {"check_same_thread": False}
        else:
            kwargs["pool_pre_ping"] = True

        # Before anything below can write to the file.
        (refuse_damaged if start_fresh else refuse_unusable)(self.url)
        self.engine: Engine = create_engine(self.url, **kwargs)
        self.dialect = self.engine.dialect.name
        if self.dialect == "sqlite":
            event.listen(self.engine, "connect", _configure_sqlite)
        s.metadata.create_all(self.engine)
        self._ensure_schema_version()
        logger.info(f"TradingStore ready ({self.dialect}: {parsed.render_as_string(hide_password=True)})")

    # ── Schema ──────────────────────────────────────────────

    def _ensure_schema_version(self) -> None:
        with self.engine.connect() as conn:
            current = conn.execute(
                select(s.schema_info.c.value).where(s.schema_info.c.key == "schema_version")
            ).scalar_one_or_none()
        if current is not None and int(current) < s.SCHEMA_VERSION:
            from trading_ai.storage.money import backup_before_v7
            backup_before_v7(self.engine, int(current))   # outside the migration transaction
        with self.engine.begin() as conn:
            row = conn.execute(
                select(s.schema_info.c.value).where(s.schema_info.c.key == "schema_version")
            ).scalar_one_or_none()
            if row is None:
                conn.execute(insert(s.schema_info).values(key="schema_version",
                                                          value=str(s.SCHEMA_VERSION)))
            elif int(row) > s.SCHEMA_VERSION:
                raise RuntimeError(
                    f"Database schema v{row} is newer than this code (v{s.SCHEMA_VERSION}). "
                    "Upgrade trading-ai before using this database."
                )
            elif int(row) < s.SCHEMA_VERSION:
                migrate(conn, int(row), s.SCHEMA_VERSION)
                conn.execute(update(s.schema_info)
                             .where(s.schema_info.c.key == "schema_version")
                             .values(value=str(s.SCHEMA_VERSION)))

    def dispose(self) -> None:
        self.engine.dispose()

    # ── Low-level helpers ───────────────────────────────────

    def _upsert(self, conn: Connection, table: Table, values: Mapping[str, Any],
                keys: Iterable[str]) -> None:
        """Insert, or update the existing row with the same primary key."""
        keys = list(keys)
        updates = {k: v for k, v in values.items() if k not in keys}
        if self.dialect in ("sqlite", "postgresql"):
            # Both dialects support INSERT ... ON CONFLICT with the same API.
            if self.dialect == "sqlite":
                from sqlalchemy.dialects.sqlite import insert as sqlite_insert
                stmt: Any = sqlite_insert(table).values(**values)
            else:
                from sqlalchemy.dialects.postgresql import insert as pg_insert
                stmt = pg_insert(table).values(**values)
            if updates:
                stmt = stmt.on_conflict_do_update(index_elements=keys, set_=updates)
            else:
                stmt = stmt.on_conflict_do_nothing(index_elements=keys)
            conn.execute(stmt)
            return
        # Portable fallback for other databases.
        where = [table.c[k] == values[k] for k in keys]
        exists = conn.execute(select(func.count()).select_from(table).where(*where)).scalar()
        if exists:
            if updates:
                conn.execute(update(table).where(*where).values(**updates))
        else:
            conn.execute(insert(table).values(**values))

    @staticmethod
    def _rows(result: Any) -> list[dict[str, Any]]:
        out = []
        for row in result.mappings():
            d = dict(row)
            for k, v in d.items():
                if isinstance(v, datetime):
                    d[k] = utc(v)
            out.append(d)
        return out

    # ── Runs ────────────────────────────────────────────────

    def start_run(self, run_id: str, broker: str, mode: str, book: str,
                  symbols: Iterable[str] = (), initial_capital: float | None = None) -> None:
        with self.engine.begin() as conn:
            # Readers take the newest started_at as the current run. Windows clocks can
            # give two quick starts the same time, so keep the later one strictly later.
            started = _now()
            while conn.execute(select(s.runs.c.run_id)
                               .where(s.runs.c.started_at == started)).first():
                started += timedelta(microseconds=1)
            conn.execute(insert(s.runs).values(
                run_id=run_id, broker=broker, mode=mode, book=book,
                symbols=",".join(symbols), initial_capital=initial_capital,
                started_at=started,
            ))

    def end_run(self, run_id: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(update(s.runs).where(s.runs.c.run_id == run_id)
                         .values(stopped_at=_now()))

    # ── Orders & fills ──────────────────────────────────────

    def get_order(self, order_id: str, conn: Connection | None = None) -> dict[str, Any] | None:
        stmt = select(s.orders).where(s.orders.c.order_id == order_id)
        if conn is not None:
            rows = self._rows(conn.execute(stmt))
        else:
            with self.engine.connect() as c:
                rows = self._rows(c.execute(stmt))
        return rows[0] if rows else None

    def upsert_order(self, conn: Connection, values: Mapping[str, Any]) -> None:
        self._upsert(conn, s.orders, values, keys=["order_id"])

    def insert_fill(self, conn: Connection, values: Mapping[str, Any]) -> None:
        self._upsert(conn, s.fills, values, keys=["fill_id"])

    def free_fill_time(self, conn: Connection, book: str, symbol: str,
                       at: datetime) -> datetime:
        """``at``, or the first moment after it that sorts behind the symbol's other fills.

        Fills are replayed by time, and two in quick succession can share one (Windows
        clocks tick coarsely): a sale would then be able to replay before its purchase.
        The microsecond before stays free too, for a split entered just ahead of a fill.
        """
        step = timedelta(microseconds=1)
        while conn.execute(select(s.fills.c.fill_id).where(
                s.fills.c.book == book, s.fills.c.symbol == symbol,
                s.fills.c.timestamp.between(at - step, at))).first():
            at += step
        return at

    def insert_trade(self, conn: Connection, values: Mapping[str, Any]) -> None:
        self._upsert(conn, s.trades, values, keys=["trade_id"])

    def open_orders(self, book: str) -> list[dict[str, Any]]:
        """Orders in this book that have not reached a final state yet."""
        with self.engine.connect() as conn:
            return self._rows(conn.execute(
                select(s.orders)
                .where(s.orders.c.book == book,
                       s.orders.c.status.not_in(FINAL_ORDER_STATUSES))
                .order_by(s.orders.c.created_at)
            ))

    def fills_for_book(self, book: str) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            return self._rows(conn.execute(
                select(s.fills).where(s.fills.c.book == book)
                .order_by(s.fills.c.timestamp, s.fills.c.fill_id)
            ))

    # ── Positions & balances ────────────────────────────────

    def replace_positions(self, book: str, broker: str, rows: list[dict[str, Any]]) -> None:
        """Make the positions table for ``book`` match ``rows`` exactly."""
        now = _now()
        with self.engine.begin() as conn:
            conn.execute(delete(s.positions).where(s.positions.c.book == book))
            for r in rows:
                conn.execute(insert(s.positions).values(
                    book=book, broker=broker, updated_at=now, **r))

    def record_balance(self, *, run_id: str, book: str, broker: str, cash: float,
                       equity: float, account_id: str | None = None,
                       buying_power: float | None = None, currency: str = "USD",
                       unrealised_pnl: float | None = None, open_positions: int = 0,
                       timestamp: datetime | None = None) -> None:
        with self.engine.begin() as conn:
            conn.execute(insert(s.balance_snapshots).values(
                run_id=run_id, book=book, broker=broker, account_id=account_id,
                timestamp=utc(timestamp) or _now(), cash=cash, equity=equity,
                buying_power=buying_power, currency=currency,
                unrealised_pnl=unrealised_pnl, open_positions=open_positions,
            ))

    # ── Income (interest, dividends) ────────────────────────

    def record_income(self, *, run_id: str, book: str, source: str, amount: float,
                      timestamp: datetime | None = None) -> None:
        with self.engine.begin() as conn:
            conn.execute(insert(s.income).values(
                income_id=uuid.uuid4().hex, run_id=run_id, book=book, source=source,
                amount=amount, timestamp=utc(timestamp) or _now()))

    def income_rows(self, book: str | None = None, since: datetime | None = None,
                    source: str | None = None) -> list[dict[str, Any]]:
        stmt = select(s.income).order_by(s.income.c.timestamp)
        if book:
            stmt = stmt.where(s.income.c.book == book)
        if since:
            stmt = stmt.where(s.income.c.timestamp >= utc(since))
        if source:
            stmt = stmt.where(s.income.c.source == source)
        with self.engine.connect() as conn:
            return self._rows(conn.execute(stmt))

    def sleeve_symbols(self, book: str | None = None) -> set[str]:
        """Funds the sleeve has bought; their sales (also by a stop) are its trades."""
        stmt = select(s.fills.c.symbol).where(s.fills.c.strategy_id == "sleeve").distinct()
        if book:
            stmt = stmt.where(s.fills.c.book == book)
        with self.engine.connect() as conn:
            return set(conn.execute(stmt).scalars())

    # ── Read API (for CLI, dashboard, future mobile API) ────

    def recent_trades(self, limit: int = 50, book: str | None = None,
                      symbol: str | None = None) -> list[dict[str, Any]]:
        stmt = select(s.trades).order_by(desc(s.trades.c.exit_time)).limit(limit)
        if book:
            stmt = stmt.where(s.trades.c.book == book)
        if symbol:
            stmt = stmt.where(s.trades.c.symbol == symbol.upper())
        with self.engine.connect() as conn:
            return self._rows(conn.execute(stmt))

    def recent_orders(self, limit: int = 50, book: str | None = None) -> list[dict[str, Any]]:
        stmt = select(s.orders).order_by(desc(s.orders.c.created_at)).limit(limit)
        if book:
            stmt = stmt.where(s.orders.c.book == book)
        with self.engine.connect() as conn:
            return self._rows(conn.execute(stmt))

    def current_positions(self, book: str | None = None) -> list[dict[str, Any]]:
        stmt = select(s.positions).order_by(s.positions.c.book, s.positions.c.symbol)
        if book:
            stmt = stmt.where(s.positions.c.book == book)
        with self.engine.connect() as conn:
            return self._rows(conn.execute(stmt))

    def balance_history(self, book: str | None = None, since: datetime | None = None,
                        limit: int = 10_000) -> list[dict[str, Any]]:
        stmt = select(s.balance_snapshots).order_by(s.balance_snapshots.c.timestamp).limit(limit)
        if book:
            stmt = stmt.where(s.balance_snapshots.c.book == book)
        if since:
            stmt = stmt.where(s.balance_snapshots.c.timestamp >= utc(since))
        with self.engine.connect() as conn:
            return self._rows(conn.execute(stmt))

    def latest_balance(self, book: str | None = None) -> dict[str, Any] | None:
        stmt = select(s.balance_snapshots).order_by(
            desc(s.balance_snapshots.c.timestamp), desc(s.balance_snapshots.c.id)).limit(1)
        if book:
            stmt = stmt.where(s.balance_snapshots.c.book == book)
        with self.engine.connect() as conn:
            rows = self._rows(conn.execute(stmt))
        return rows[0] if rows else None

    def recent_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            return self._rows(conn.execute(
                select(s.runs).order_by(desc(s.runs.c.started_at)).limit(limit)))

    def trade_summary(self, book: str | None = None) -> dict[str, Any]:
        """Count, win rate and realised P&L over all stored trades."""
        t = s.trades
        stmt = select(
            func.count().label("trades"),
            func.coalesce(func.sum(t.c.net_pnl), 0.0).label("realised_pnl"),
            func.coalesce(func.sum(case((t.c.net_pnl > 0, 1), else_=0)), 0).label("winners"),
        )
        if book:
            stmt = stmt.where(t.c.book == book)
        with self.engine.connect() as conn:
            row = conn.execute(stmt).mappings().one()
        n = int(row["trades"])
        return {
            "trades": n,
            "winners": int(row["winners"]),
            "win_rate": (int(row["winners"]) / n) if n else 0.0,
            "realised_pnl": float(row["realised_pnl"]),
        }


class StoredTradeSource:
    """
    Read closed trades back as ``core.models.Trade`` objects.

    Satisfies the ``TradeSource`` protocol used by the phone API
    (``list_trades() -> list[Trade]``), so the app can show history that
    survived restarts instead of only the current run's in-memory fills.
    """

    def __init__(self, store: TradingStore, book: str | None = None, limit: int = 500) -> None:
        self.store = store
        self.book = book
        self.limit = limit

    def list_trades(self) -> list[Trade]:
        rows = self.store.recent_trades(limit=self.limit, book=self.book)
        return [
            Trade(
                trade_id=r["trade_id"],
                symbol=r["symbol"],
                side=OrderSide(r["side"]),
                quantity=r["quantity"],
                entry_price=r["entry_price"],
                exit_price=r["exit_price"],
                entry_time=r["entry_time"],
                exit_time=r["exit_time"],
                commission=r["commission"],
                slippage=r["slippage"],
                signal_id=r["signal_id"],
                notes=r["notes"] or "",
            )
            for r in rows
        ]
