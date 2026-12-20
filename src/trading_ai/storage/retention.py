"""
Data retention: keep the database bounded without losing anything that matters.

Kept forever: orders, fills, trades, transfers, the funding ledger and the
audit log. Pruned (when older than the policy):

``balance_snapshots``
    Raw rows (one per engine cycle) older than ``TRADING_RETENTION_SNAPSHOT_DAYS``
    (default 90) are thinned to the **last snapshot of each UTC day** per book,
    so the daily equity curve keeps its shape.

``events`` (the hash-chained activity feed)
    Rows older than ``TRADING_RETENTION_EVENTS_DAYS`` (default 180) are removed
    from the **front** of each book's chain only, so what remains is still one
    unbroken chain. Warning and error rows are first copied, hashes and all, to
    ``events_archive``; info rows are counted in the checkpoint. The checkpoint
    (``event_checkpoints``) records the hash of the last removed row, and
    ``verify_events`` checks the remaining chain from there.

Every prune writes a ``retention_log`` row saying what range was summarised
and how many rows went. A value of 0 days disables that rule. Nothing is
deleted without ``dry_run=False``; take a backup first (the nightly backup
does).
"""

from __future__ import annotations

import json
import os
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    delete,
    insert,
    inspect,
    select,
)
from sqlalchemy.engine import Connection, Engine

from trading_ai.storage import chain
from trading_ai.storage import schema as s

SNAPSHOT_DAYS_ENV = "TRADING_RETENTION_SNAPSHOT_DAYS"
EVENTS_DAYS_ENV = "TRADING_RETENTION_EVENTS_DAYS"
_BATCH = 500

metadata = MetaData()

retention_log = Table(
    "retention_log", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("at", DateTime(timezone=True), nullable=False),
    Column("table_name", String(64), nullable=False),
    Column("book", String(128)),
    Column("range_from", DateTime(timezone=True)),
    Column("range_to", DateTime(timezone=True)),
    Column("rows_removed", Integer, nullable=False),
    Column("detail", Text, nullable=False, default="{}"),     # JSON summary
)

event_checkpoints = Table(
    "event_checkpoints", metadata,
    Column("book", String(128), primary_key=True),
    Column("through_id", BigInteger, nullable=False),       # last removed events.id
    Column("head_hash", String(64), nullable=False),         # its hash = next row's prev_hash
    Column("removed", Integer, nullable=False),              # cumulative rows removed
    Column("by_level", Text, nullable=False, default="{}"),  # cumulative counts, JSON
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

events_archive = Table(
    "events_archive", metadata,
    Column("book", String(128), primary_key=True),
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("at", DateTime(timezone=True), nullable=False),
    Column("kind", String(32), nullable=False),
    Column("level", String(16), nullable=False),
    Column("message", Text, nullable=False),
    Column("symbol", String(32)),
    Column("data", Text, nullable=False, default="{}"),
    Column("prev_hash", String(64), nullable=False),
    Column("hash", String(64), nullable=False),
)


@dataclass(frozen=True)
class RetentionPolicy:
    snapshot_days: int = 90
    events_days: int = 180

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> RetentionPolicy:
        env = os.environ if env is None else env

        def days(name: str, default: int) -> int:
            raw = env.get(name, "").strip()
            if not raw:
                return default
            try:
                value = int(raw)
            except ValueError:
                raise ValueError(f"{name} must be a whole number of days, got {raw!r}") from None
            if value < 0:
                raise ValueError(f"{name} can't be negative (0 keeps everything)")
            return value

        return cls(days(SNAPSHOT_DAYS_ENV, cls.snapshot_days), days(EVENTS_DAYS_ENV, cls.events_days))


@dataclass
class PruneItem:
    table: str
    book: str | None
    rows_removed: int
    range_from: datetime | None
    range_to: datetime | None
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class PruneReport:
    dry_run: bool
    items: list[PruneItem] = field(default_factory=list)

    @property
    def total(self) -> int:
        return sum(i.rows_removed for i in self.items)


def _utc(ts: datetime) -> datetime:
    return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)


def _delete_ids(conn: Connection, column: Any, ids: list[Any], *extra: Any) -> None:
    for i in range(0, len(ids), _BATCH):
        conn.execute(delete(column.table).where(column.in_(ids[i:i + _BATCH]), *extra))


def _log(conn: Connection, item: PruneItem, now: datetime) -> None:
    conn.execute(insert(retention_log).values(
        at=now, table_name=item.table, book=item.book, range_from=item.range_from,
        range_to=item.range_to, rows_removed=item.rows_removed,
        detail=json.dumps(item.detail, sort_keys=True, default=str)))


# ── balance snapshots ────────────────────────────────────────

def _prune_snapshots(engine: Engine, cutoff: datetime, dry_run: bool,
                     now: datetime) -> list[PruneItem]:
    b = s.balance_snapshots
    stmt = (select(b.c.id, b.c.book, b.c.timestamp).where(b.c.timestamp < cutoff)
            .order_by(b.c.book, b.c.timestamp, b.c.id))
    with engine.connect() as conn:
        rows = conn.execute(stmt).all()
    per_book: dict[str, dict[date, list[tuple[int, datetime]]]] = {}
    for rid, book, ts in rows:
        ts = _utc(ts)
        per_book.setdefault(book, {}).setdefault(ts.date(), []).append((rid, ts))

    items: list[PruneItem] = []
    for book, days in per_book.items():
        drop = [rid for day in days.values() for rid, _ in day[:-1]]   # keep the day's last
        if not drop:
            continue
        all_ts = [ts for day in days.values() for _, ts in day]
        item = PruneItem("balance_snapshots", book, len(drop), min(all_ts), max(all_ts),
                         {"days_kept": len(days), "rule": "last snapshot per UTC day"})
        items.append(item)
        if not dry_run:
            with engine.begin() as conn:
                _delete_ids(conn, b.c.id, drop)
                _log(conn, item, now)
    return items


# ── events (hash chained) ────────────────────────────────────

def _checkpoint(conn: Connection, book: str) -> dict[str, Any] | None:
    row = conn.execute(select(event_checkpoints).where(event_checkpoints.c.book == book)).mappings().first()
    return dict(row) if row else None


def _prune_events(engine: Engine, cutoff: datetime, dry_run: bool,
                  now: datetime) -> list[PruneItem]:
    from trading_ai.storage.events import events

    with engine.connect() as conn:
        if not inspect(conn).has_table("events"):
            return []
        book_list = [bk for (bk,) in conn.execute(select(events.c.book).distinct())]

    items: list[PruneItem] = []
    for book in sorted(book_list):
        with engine.connect() as conn:
            rows = conn.execute(select(events).where(events.c.book == book)
                                .order_by(events.c.id)).mappings().all()
        prefix = []
        for r in rows:                 # only the front of the chain, so the rest stays linked
            if _utc(r["at"]) >= cutoff:
                break
            prefix.append(dict(r))
        if len(prefix) == len(rows) and prefix:
            prefix.pop()               # always keep the newest row so appends keep chaining
        if not prefix:
            continue
        levels = Counter(r["level"] for r in prefix)
        kinds = Counter(r["kind"] for r in prefix)
        archived = [r for r in prefix if r["level"] != "info"]
        last = prefix[-1]
        item = PruneItem("events", book, len(prefix), _utc(prefix[0]["at"]), _utc(last["at"]),
                         {"by_level": dict(levels), "by_kind": dict(kinds),
                          "archived": len(archived), "through_id": last["id"]})
        items.append(item)
        if dry_run:
            continue
        with chain.write_lock(), engine.begin() as conn:
            chain.pg_xact_lock(conn, f"events:{book}")
            for a in archived:
                exists = conn.execute(select(events_archive.c.id).where(
                    events_archive.c.book == book, events_archive.c.id == a["id"])).first()
                if not exists:
                    conn.execute(insert(events_archive).values(**a))
            cp = _checkpoint(conn, book)
            total = Counter(json.loads(cp["by_level"])) if cp else Counter()
            total.update(levels)
            values = {"through_id": last["id"], "head_hash": last["hash"],
                      "removed": (cp["removed"] if cp else 0) + len(prefix),
                      "by_level": json.dumps(dict(total), sort_keys=True), "updated_at": now}
            if cp:
                conn.execute(event_checkpoints.update()
                             .where(event_checkpoints.c.book == book).values(**values))
            else:
                conn.execute(insert(event_checkpoints).values(book=book, **values))
            _delete_ids(conn, events.c.id, [r["id"] for r in prefix], events.c.book == book)
            _log(conn, item, now)
    return items


def verify_events(engine: Engine, book: str) -> chain.ChainReport:
    """Like ``EventStore.verify`` but aware of pruning: the chain may start at
    the checkpoint's hash instead of the genesis hash. Archived rows are each
    checked against their own stored ``prev_hash``."""
    from trading_ai.storage.events import EVENT_HASHED_FIELDS, events

    metadata.create_all(engine)
    with engine.connect() as conn:
        cp = _checkpoint(conn, book)
        rows = conn.execute(select(events).where(events.c.book == book)
                            .order_by(events.c.id)).mappings().all()
        archived = conn.execute(select(events_archive).where(events_archive.c.book == book)
                                .order_by(events_archive.c.id)).mappings().all()
    for r in archived:
        if r["hash"] != chain.link_hash(r["prev_hash"], {f: r[f] for f in EVENT_HASHED_FIELDS}):
            return chain.ChainReport(False, 0, bad_id=r["id"], reason="archived row changed")
    if cp is None:
        return chain.verify_rows(rows, EVENT_HASHED_FIELDS)
    prev, checked = cp["head_hash"], 0
    for r in rows:
        if r["id"] <= cp["through_id"]:
            return chain.ChainReport(False, checked, head=prev, bad_id=r["id"],
                                     reason="row older than the prune checkpoint is still present")
        if r["prev_hash"] != prev:
            return chain.ChainReport(False, checked, head=prev, bad_id=r["id"],
                                     reason="prev_hash doesn't match the row before (row removed or reordered)")
        if r["hash"] != chain.link_hash(prev, {f: r[f] for f in EVENT_HASHED_FIELDS}):
            return chain.ChainReport(False, checked, head=prev, bad_id=r["id"],
                                     reason="contents changed after writing")
        prev, checked = r["hash"], checked + 1
    return chain.ChainReport(True, checked, legacy=0, head=prev if checked else cp["head_hash"])


def prune(engine: Engine, policy: RetentionPolicy | None = None, *, dry_run: bool = True,
          now: datetime | None = None) -> PruneReport:
    """Apply the retention policy. ``dry_run`` (the default) only reports."""
    policy = policy or RetentionPolicy.from_env()
    now = _utc(now or datetime.now(UTC))
    metadata.create_all(engine)
    report = PruneReport(dry_run)
    if policy.snapshot_days:
        report.items += _prune_snapshots(engine, now - timedelta(days=policy.snapshot_days),
                                         dry_run, now)
    if policy.events_days:
        report.items += _prune_events(engine, now - timedelta(days=policy.events_days), dry_run, now)
    return report


def history(engine: Engine, limit: int = 50) -> list[dict[str, Any]]:
    """Past prunes, newest first."""
    metadata.create_all(engine)
    with engine.connect() as conn:
        return [dict(r) for r in conn.execute(select(retention_log)
                                              .order_by(retention_log.c.id.desc()).limit(limit)).mappings()]
