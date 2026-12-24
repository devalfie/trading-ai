"""
Replay a book's fills into per-strategy, per-symbol P&L, in exact decimals.

This is the one accounting routine behind both the promotion record (daily
P&L of one strategy) and attribution (P&L split by strategy, symbol and
long/short). Average-cost per (strategy, symbol) position, signed quantity:
a fill on the opposite side first closes the open position (realising P&L,
booked to the direction that was closed) and any remainder opens a new one.

Commissions are a separate cost line. Slippage is already inside fill prices,
so it is part of gross P&L and is never subtracted twice.

Open positions are marked at the latest known price for the symbol: the last
fill price in the book up to that moment (any strategy), or a caller-supplied
mark (``positions.last_price``) for "now".
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.engine import Engine

UNATTRIBUTED = "unattributed"
ZERO = Decimal(0)
MARK_MAX_AGE = timedelta(hours=36)


def dec(x: Any) -> Decimal:
    """Decimal from a stored float without binary noise (money columns are 8 dp)."""
    if x is None:
        return ZERO
    if isinstance(x, Decimal):
        return x
    return Decimal(repr(float(x))).quantize(Decimal("1e-8"))


@dataclass(frozen=True)
class Fill:
    timestamp: datetime
    strategy_id: str
    symbol: str
    side: str          # buy | sell
    quantity: Decimal
    price: Decimal
    commission: Decimal
    split: bool = False   # a stock split: ``quantity`` is the change in share count

    @property
    def signed_qty(self) -> Decimal:
        return self.quantity if self.side.lower() == "buy" else -self.quantity


@dataclass
class Position:
    qty: Decimal = ZERO          # signed: + long, - short
    avg: Decimal = ZERO

    @property
    def direction(self) -> str:
        return "long" if self.qty > 0 else "short"


@dataclass
class Bucket:
    """Accumulated P&L for one (strategy, symbol, direction)."""
    realised: Decimal = ZERO
    unrealised: Decimal = ZERO
    commission: Decimal = ZERO
    fills: int = 0
    notional: Decimal = ZERO

    @property
    def gross(self) -> Decimal:
        return self.realised + self.unrealised

    @property
    def net(self) -> Decimal:
        return self.gross - self.commission


@dataclass
class Book:
    """Replay state: positions, last prices and accumulated buckets."""
    positions: dict[tuple[str, str], Position] = field(default_factory=lambda: defaultdict(Position))
    last_price: dict[str, Decimal] = field(default_factory=dict)
    buckets: dict[tuple[str, str, str], Bucket] = field(default_factory=lambda: defaultdict(Bucket))

    def apply(self, f: Fill) -> None:
        if f.split:
            self._split(f)
            return
        self.last_price[f.symbol] = f.price
        pos = self.positions[(f.strategy_id, f.symbol)]
        qty = f.signed_qty
        opening_dir = "long" if qty > 0 else "short"
        # Costs and activity go to the direction the fill opens or closes.
        closing = pos.qty != 0 and (pos.qty > 0) != (qty > 0)
        b = self.buckets[(f.strategy_id, f.symbol, pos.direction if closing else opening_dir)]
        b.commission += f.commission
        b.fills += 1
        b.notional += f.quantity * f.price
        if closing:
            closed = min(abs(qty), abs(pos.qty))
            sign = Decimal(1) if pos.qty > 0 else Decimal(-1)
            b.realised += (f.price - pos.avg) * closed * sign
            remaining = abs(qty) - closed
            pos.qty -= closed * sign
            if pos.qty == 0:
                pos.avg = ZERO
            if remaining > 0:   # flipped through zero: the rest opens the other way
                pos.qty = remaining * (Decimal(1) if qty > 0 else Decimal(-1))
                pos.avg = f.price
        else:
            new_qty = pos.qty + qty
            pos.avg = (pos.avg * abs(pos.qty) + f.price * abs(qty)) / abs(new_qty)
            pos.qty = new_qty

    def _split(self, f: Fill) -> None:
        """Share counts scale and prices shrink to match; no P&L."""
        mine = [p for (_, sym), p in self.positions.items() if sym == f.symbol]
        held = sum((p.qty for p in mine), ZERO)
        if held == 0 or held + f.signed_qty == 0:
            return
        ratio = (held + f.signed_qty) / held
        for p in mine:
            p.qty *= ratio
            p.avg /= ratio
        if f.symbol in self.last_price:
            self.last_price[f.symbol] /= ratio

    def unrealised(self, marks: Mapping[str, Decimal] | None = None,
                   strategy_id: str | None = None) -> dict[tuple[str, str, str], Decimal]:
        out: dict[tuple[str, str, str], Decimal] = {}
        for (sid, sym), pos in self.positions.items():
            if pos.qty == 0 or (strategy_id is not None and sid != strategy_id):
                continue
            px = (marks or {}).get(sym, self.last_price.get(sym))
            if px is None:
                continue
            out[(sid, sym, pos.direction)] = (px - pos.avg) * pos.qty
        return out

    def equity(self, strategy_id: str, marks: Mapping[str, Decimal] | None = None) -> Decimal:
        """Cumulative net P&L of one strategy: realised + marked open positions - commissions."""
        realised = sum((b.realised - b.commission for (sid, _, _), b in self.buckets.items()
                        if sid == strategy_id), ZERO)
        return realised + sum(self.unrealised(marks, strategy_id).values(), ZERO)


def load_fills(engine: Engine, book: str, until: datetime | None = None) -> list[Fill]:
    from trading_ai.storage import schema as s
    q = select(s.fills).where(s.fills.c.book == book)
    if until is not None:
        q = q.where(s.fills.c.timestamp <= until)
    q = q.order_by(s.fills.c.timestamp, s.fills.c.fill_id)
    with engine.connect() as conn:
        rows = conn.execute(q).mappings().all()
    return [Fill(timestamp=_aware(r["timestamp"]), strategy_id=r["strategy_id"] or UNATTRIBUTED,
                 symbol=r["symbol"], side=r["side"], quantity=dec(r["quantity"]), price=dec(r["price"]),
                 commission=dec(r["commission"]),
                 split=str(r["order_id"]).startswith("split:")) for r in rows]


def _aware(ts: datetime) -> datetime:
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)  # SQLite drops the zone


def latest_marks(engine: Engine, book: str) -> dict[str, Decimal]:
    """``positions.last_price`` per symbol: the freshest mark the engine stored."""
    from trading_ai.storage import schema as s
    q = select(s.positions.c.symbol, s.positions.c.last_price).where(s.positions.c.book == book)
    with engine.connect() as conn:
        return {r.symbol: dec(r.last_price) for r in conn.execute(q) if r.last_price}


def fresh_marks(engine: Engine, book: str, now: datetime) -> dict[str, Decimal]:
    """:func:`latest_marks` saved recently enough to count as the current price."""
    from trading_ai.storage import schema as s
    q = select(s.positions.c.symbol, s.positions.c.last_price, s.positions.c.updated_at
               ).where(s.positions.c.book == book)
    with engine.connect() as conn:
        return {r.symbol: dec(r.last_price) for r in conn.execute(q)
                if r.last_price and now - _aware(r.updated_at) <= MARK_MAX_AGE}


def day_of(ts: datetime) -> date:
    return ts.date()


def replay(fills: Iterable[Fill]) -> Book:
    book = Book()
    for f in fills:
        book.apply(f)
    return book
