"""
Saved protective exit levels (stop-loss / take-profit) per book and symbol,
so they survive restarts. Own MetaData: doesn't change the history schema
version; the table is created on first use.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    MetaData,
    String,
    Table,
    delete,
    insert,
    inspect,
    select,
    text,
)
from sqlalchemy.engine import Engine

metadata = MetaData()

protective_exits = Table(
    "protective_exits", metadata,
    Column("book", String(128), primary_key=True),
    Column("symbol", String(32), primary_key=True),
    Column("side", String(8), nullable=False),           # side of the position: buy = long
    Column("stop_loss", Float(precision=53)),
    Column("take_profit", Float(precision=53)),
    Column("trail_pct", Float(precision=53)),
    Column("best_price", Float(precision=53)),           # high-water mark for trailing
    Column("broker_managed", Boolean, default=False),    # bracket legs at the broker hold them
    Column("stop_from", String(10)),                     # day whose prices each level is in
    Column("target_from", String(10)),
    Column("best_from", String(10)),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

pending_exits = Table(           # stop and target of an entry not yet confirmed
    "pending_exits", metadata,
    Column("book", String(128), primary_key=True),
    Column("symbol", String(32), primary_key=True),
    Column("side", String(8), nullable=False),
    Column("entry_price", Float(precision=53)),
    Column("stop_loss", Float(precision=53)),
    Column("take_profit", Float(precision=53)),
    Column("created_at", DateTime(timezone=True), nullable=False),
)


class ExitStore:
    def __init__(self, engine: Engine, book: str) -> None:
        self.engine = engine
        self.book = book
        metadata.create_all(engine)
        cols = {c["name"] for c in inspect(engine).get_columns("protective_exits")}
        for name, kind in (("broker_managed", "BOOLEAN"), ("stop_from", "VARCHAR(10)"),
                           ("target_from", "VARCHAR(10)"), ("best_from", "VARCHAR(10)")):
            if name not in cols:  # table created before this column existed
                with engine.begin() as conn:
                    conn.execute(text(f"ALTER TABLE protective_exits ADD COLUMN {name} {kind}"))

    def load(self) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            return [dict(r) for r in conn.execute(
                select(protective_exits).where(protective_exits.c.book == self.book)).mappings()]

    def save(self, symbol: str, values: dict[str, Any]) -> None:
        with self.engine.begin() as conn:
            conn.execute(delete(protective_exits).where(
                protective_exits.c.book == self.book, protective_exits.c.symbol == symbol))
            conn.execute(insert(protective_exits).values(
                book=self.book, symbol=symbol, updated_at=datetime.now(UTC), **values))

    def remove(self, symbol: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(delete(protective_exits).where(
                protective_exits.c.book == self.book, protective_exits.c.symbol == symbol))

    # ── intended levels, saved before the order is sent ─────

    def save_intent(self, symbol: str, values: dict[str, Any]) -> None:
        with self.engine.begin() as conn:
            conn.execute(delete(pending_exits).where(
                pending_exits.c.book == self.book, pending_exits.c.symbol == symbol))
            conn.execute(insert(pending_exits).values(
                book=self.book, symbol=symbol, created_at=datetime.now(UTC), **values))

    def load_intents(self) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            return [dict(r) for r in conn.execute(
                select(pending_exits).where(pending_exits.c.book == self.book)).mappings()]

    def remove_intent(self, symbol: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(delete(pending_exits).where(
                pending_exits.c.book == self.book, pending_exits.c.symbol == symbol))
