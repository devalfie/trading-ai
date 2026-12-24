"""
Saved engine control state (paused / killed) per book, so a restart after a
pause, a circuit-breaker trip or a kill does NOT quietly resume trading, and
the equity the daily / weekly loss limits measure from, so a restart does not
forget losses already made. Own MetaData, created on first use.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from loguru import logger
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    MetaData,
    String,
    Table,
    Text,
    delete,
    insert,
    select,
)
from sqlalchemy.engine import Engine

from trading_ai.storage.money import Money

STATE_ACTION = "engine.state"      # audit entry for each pause, kill and resume

metadata = MetaData()

engine_state = Table(
    "engine_state", metadata,
    Column("book", String(128), primary_key=True),
    Column("paused", Boolean, nullable=False, default=False),
    Column("halted", Boolean, nullable=False, default=False),   # kill switch / emergency stop
    Column("reason", Text),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

loss_baselines = Table(
    "loss_baselines", metadata,
    Column("book", String(128), primary_key=True),
    Column("day", String(10), nullable=False),          # last day seen (engine clock, ISO date)
    Column("daily_start", Money, nullable=False),       # equity the day's P&L is measured from
    Column("weekly_start", Money, nullable=False),      # same, for that day's ISO week
    Column("last_equity", Money, nullable=False),       # start of the next day / week
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

drawdown_marks = Table(
    "drawdown_marks", metadata,
    Column("book", String(128), primary_key=True),
    Column("peak", Money, nullable=False),     # the 10% stop's peak (Resume may re-base it)
    Column("high", Money, nullable=False),     # highest equity ever: the 20% floor
    Column("updated_at", DateTime(timezone=True), nullable=False),
)


class EngineStateStore:
    def __init__(self, engine: Engine, book: str) -> None:
        self.engine = engine
        self.book = book
        metadata.create_all(engine)

    def load(self) -> dict[str, Any] | None:
        with self.engine.connect() as conn:
            row = conn.execute(select(engine_state).where(
                engine_state.c.book == self.book)).mappings().first()
        return dict(row) if row else None

    def save(self, paused: bool, halted: bool, reason: str | None) -> None:
        was = self.load()
        changed = (paused, halted) != ((bool(was["paused"]), bool(was["halted"])) if was
                                       else (False, False))
        with self.engine.begin() as conn:
            conn.execute(delete(engine_state).where(engine_state.c.book == self.book))
            conn.execute(insert(engine_state).values(
                book=self.book, paused=paused, halted=halted, reason=reason,
                updated_at=datetime.now(UTC)))
        if changed:
            self._log(paused, halted, reason)

    def _log(self, paused: bool, halted: bool, reason: str | None) -> None:
        """Keep the history: the row above only holds the current state."""
        try:
            from trading_ai.funding.store import FundingStore
            FundingStore(self.engine).audit("engine", STATE_ACTION, "ok", target=self.book,
                                            paused=paused, halted=halted, reason=reason)
        except Exception as exc:  # noqa: BLE001 - the state itself is already saved
            logger.warning(f"Could not log the engine state change: {exc}")

    def load_baselines(self) -> dict[str, Any] | None:
        with self.engine.connect() as conn:
            row = conn.execute(select(loss_baselines).where(
                loss_baselines.c.book == self.book)).mappings().first()
        return dict(row) if row else None

    def save_baselines(self, values: dict[str, Any]) -> None:
        with self.engine.begin() as conn:
            conn.execute(delete(loss_baselines).where(loss_baselines.c.book == self.book))
            conn.execute(insert(loss_baselines).values(
                book=self.book, updated_at=datetime.now(UTC), **values))

    def load_marks(self) -> dict[str, Any] | None:
        with self.engine.connect() as conn:
            row = conn.execute(select(drawdown_marks).where(
                drawdown_marks.c.book == self.book)).mappings().first()
        return dict(row) if row else None

    def save_marks(self, values: dict[str, Any]) -> None:
        with self.engine.begin() as conn:
            conn.execute(delete(drawdown_marks).where(drawdown_marks.c.book == self.book))
            conn.execute(insert(drawdown_marks).values(
                book=self.book, updated_at=datetime.now(UTC), **values))
