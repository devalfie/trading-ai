"""Read-only queries the reports need. Every function takes a SQLAlchemy engine."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, func, inspect, select
from sqlalchemy.engine import Engine

from trading_ai.reporting.lots import TaxFill
from trading_ai.storage import schema as s


def utc(ts: datetime | None) -> datetime | None:
    if ts is None:
        return None
    return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)


def _rows(engine: Engine, stmt: Any) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        out = [dict(r) for r in conn.execute(stmt).mappings()]
    for r in out:
        for k, v in r.items():
            if isinstance(v, datetime):
                r[k] = utc(v)
    return out


def books(engine: Engine) -> list[str]:
    """Books with any fills or balance snapshots, most recently active first."""
    latest: dict[str, datetime] = {}
    for table, col in ((s.fills, s.fills.c.timestamp),
                       (s.balance_snapshots, s.balance_snapshots.c.timestamp)):
        stmt = select(table.c.book, func.max(col)).group_by(table.c.book)
        with engine.connect() as conn:
            for book, ts in conn.execute(stmt):
                ts = utc(ts)
                if ts and (book not in latest or ts > latest[book]):
                    latest[book] = ts
    return sorted(latest, key=lambda b: latest[b], reverse=True)


def tax_fills(engine: Engine, *, book: str | None = None, live_only: bool = True) -> list[TaxFill]:
    """Every fill, oldest first. By default only fills of **live** orders count
    (paper trading is not a disposal). ``book`` restricts to one book."""
    f, o = s.fills, s.orders
    stmt = select(f, o.c.mode).select_from(f.outerjoin(o, f.c.order_id == o.c.order_id))
    conds = []
    if book is not None:
        conds.append(f.c.book == book)
    if live_only:
        conds.append(o.c.mode == "live")
    if conds:
        stmt = stmt.where(and_(*conds))
    stmt = stmt.order_by(f.c.timestamp, f.c.fill_id)
    return [TaxFill.from_row(r) for r in _rows(engine, stmt)]


def fills_between(engine: Engine, book: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
    f = s.fills
    stmt = (select(f).where(f.c.book == book, f.c.timestamp >= start, f.c.timestamp < end)
            .order_by(f.c.timestamp, f.c.fill_id))
    return _rows(engine, stmt)


def fills_until(engine: Engine, book: str, end: datetime) -> list[dict[str, Any]]:
    f = s.fills
    return _rows(engine, select(f).where(f.c.book == book, f.c.timestamp < end)
                 .order_by(f.c.timestamp, f.c.fill_id))


def trades_between(engine: Engine, book: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
    t = s.trades
    stmt = (select(t).where(t.c.book == book, t.c.exit_time >= start, t.c.exit_time < end)
            .order_by(t.c.exit_time, t.c.trade_id))
    return _rows(engine, stmt)


def income_between(engine: Engine, book: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
    t = s.income
    stmt = select(t).where(t.c.book == book, t.c.timestamp >= start, t.c.timestamp < end)
    return _rows(engine, stmt)


def snapshot_at_or_before(engine: Engine, book: str, at: datetime, *,
                          strict: bool = False) -> dict[str, Any] | None:
    """Latest snapshot at or before ``at`` (strictly before with ``strict``)."""
    b = s.balance_snapshots
    cond = b.c.timestamp < at if strict else b.c.timestamp <= at
    stmt = (select(b).where(b.c.book == book, cond)
            .order_by(b.c.timestamp.desc(), b.c.id.desc()).limit(1))
    rows = _rows(engine, stmt)
    return rows[0] if rows else None


def first_snapshot_between(engine: Engine, book: str, start: datetime,
                           end: datetime) -> dict[str, Any] | None:
    b = s.balance_snapshots
    stmt = (select(b).where(b.c.book == book, b.c.timestamp >= start, b.c.timestamp <= end)
            .order_by(b.c.timestamp, b.c.id).limit(1))
    rows = _rows(engine, stmt)
    return rows[0] if rows else None


def activity_months(engine: Engine, book: str) -> tuple[datetime | None, datetime | None]:
    """First and last activity (fill or snapshot) for a book."""
    lo: list[datetime] = []
    hi: list[datetime] = []
    for table in (s.fills, s.balance_snapshots):
        stmt = select(func.min(table.c.timestamp), func.max(table.c.timestamp)).where(
            table.c.book == book)
        with engine.connect() as conn:
            a, b = conn.execute(stmt).one()
        if a is not None:
            lo.append(utc(a))  # type: ignore[arg-type]
            hi.append(utc(b))  # type: ignore[arg-type]
    return (min(lo) if lo else None, max(hi) if hi else None)


def transfers(engine: Engine, book: str | None = None) -> list[dict[str, Any]]:
    """Funding transfers (empty if funding was never used), for ``book`` if given."""
    with engine.connect() as conn:
        if not inspect(conn).has_table("funding_transfers"):
            return []
    from trading_ai.funding.schema import transfers as t
    stmt = select(t).order_by(t.c.created_at)
    if book is not None:
        stmt = stmt.where(t.c.book == book)
    return _rows(engine, stmt)


def flow_time(row: dict[str, Any]) -> datetime | None:
    """When a transfer moves equity, same rule as ``FundingService.flows``:
    a withdrawal counts once submitted (at request time), a deposit once settled."""
    status, direction = row["status"], row["direction"]
    if direction == "deposit":
        return row["updated_at"] if status == "settled" else None
    return row["created_at"] if status in ("settled", "submitted") else None
