"""
Saved engine control state (paused / killed) per book, so a restart after a
pause, a circuit-breaker trip or a kill does NOT quietly resume trading.
Own MetaData, created on first use.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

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

metadata = MetaData()

engine_state = Table(
    "engine_state", metadata,
    Column("book", String(128), primary_key=True),
    Column("paused", Boolean, nullable=False, default=False),
    Column("halted", Boolean, nullable=False, default=False),   # kill switch / emergency stop
    Column("reason", Text),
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
        with self.engine.begin() as conn:
            conn.execute(delete(engine_state).where(engine_state.c.book == self.book))
            conn.execute(insert(engine_state).values(
                book=self.book, paused=paused, halted=halted, reason=reason,
                updated_at=datetime.now(UTC)))
