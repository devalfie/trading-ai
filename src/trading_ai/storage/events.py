"""
Durable, hash-chained engine activity (the phone's activity feed).

``ActivityLog`` keeps the last few hundred entries in memory for fast reads;
with an ``EventStore`` attached it also writes every entry here, so history
survives restarts and ``?after_id=`` polling never skips entries. One chain
per book. Own MetaData, created on first use (no schema version needed).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    Index,
    MetaData,
    String,
    Table,
    Text,
    desc,
    insert,
    inspect,
    select,
)
from sqlalchemy.engine import Engine

from trading_ai.storage import chain

if TYPE_CHECKING:
    from trading_ai.engine.activity import Activity

metadata = MetaData()

events = Table(
    "events", metadata,
    Column("book", String(128), primary_key=True),
    Column("id", BigInteger, primary_key=True, autoincrement=False),   # Activity.id (ms-based)
    Column("at", DateTime(timezone=True), nullable=False),
    Column("kind", String(32), nullable=False),
    Column("level", String(16), nullable=False),
    Column("message", Text, nullable=False),
    Column("symbol", String(32)),
    Column("data", Text, nullable=False, default="{}"),                # JSON
    Column("prev_hash", String(64), nullable=False),
    Column("hash", String(64), nullable=False),
    Index("ix_events_book_kind", "book", "kind"),
)

EVENT_HASHED_FIELDS = ("book", "id", "at", "kind", "level", "message", "symbol", "data")


def _utc(ts: datetime) -> datetime:
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


class EventStore:
    def __init__(self, engine: Engine, book: str) -> None:
        self.engine = engine
        self.book = book
        metadata.create_all(engine)

    def append(self, item: Activity) -> None:
        fields = {
            "book": self.book, "id": item.id, "at": _utc(item.at), "kind": item.kind,
            "level": item.level, "message": item.message, "symbol": item.symbol,
            "data": json.dumps(item.data, default=str, sort_keys=True),
        }
        with chain.write_lock(), self.engine.begin() as conn:
            chain.pg_xact_lock(conn, f"events:{self.book}")
            prev = conn.execute(select(events.c.hash).where(events.c.book == self.book)
                                .order_by(desc(events.c.id)).limit(1)).scalar() or chain.GENESIS
            conn.execute(insert(events).values(**fields, prev_hash=prev,
                                               hash=chain.link_hash(prev, fields)))

    def recent(self, limit: int = 50, after_id: int | None = None) -> list[Activity]:
        """Newest first, like ``ActivityLog.recent``."""
        stmt = (select(events).where(events.c.book == self.book)
                .order_by(desc(events.c.id)).limit(limit))
        if after_id is not None:
            stmt = stmt.where(events.c.id > after_id)
        with self.engine.connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        return [self._to_activity(r) for r in rows]

    def last_id(self) -> int:
        with self.engine.connect() as conn:
            return int(conn.execute(select(events.c.id).where(events.c.book == self.book)
                                    .order_by(desc(events.c.id)).limit(1)).scalar() or 0)

    def verify(self) -> chain.ChainReport:
        with self.engine.connect() as conn:
            rows = conn.execute(select(events).where(events.c.book == self.book)
                                .order_by(events.c.id)).mappings().all()
        return chain.verify_rows(rows, EVENT_HASHED_FIELDS)

    @staticmethod
    def _to_activity(r: Any) -> Activity:
        from trading_ai.engine.activity import Activity
        return Activity(int(r["id"]), _utc(r["at"]), r["kind"], r["level"], r["message"],
                        r["symbol"], json.loads(r["data"] or "{}"))


def books(engine: Engine) -> list[str]:
    """Every book with stored events (for ``audit verify``)."""
    with engine.connect() as conn:
        if not inspect(conn).has_table("events"):
            return []
        return [b for (b,) in conn.execute(select(events.c.book).distinct().order_by(events.c.book))]
