"""
Transaction cost analysis: one row per child order execution, in ``execution_tca``.

Slippage is in basis points of the **arrival mid** (the mid quote when the
engine's order reached the executor), signed so that a positive number is a
cost: a buy filled above the arrival mid, or a sell below it.

* ``slippage_bps``       fill vs the parent's arrival mid (implementation shortfall,
                         includes the market moving during a TWAP)
* ``slice_slippage_bps`` fill vs the mid when this child was placed (the pure
                         cost of crossing the spread / the limit's price)
* ``cost_usd``           signed price cost in dollars plus commission

Kept in its own MetaData and created on first use (no shared migration).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import (
    Column,
    DateTime,
    Float,
    Integer,
    MetaData,
    String,
    Table,
    create_engine,
    desc,
    insert,
    select,
)
from sqlalchemy.engine import Engine

from trading_ai.core.models import OrderSide

metadata = MetaData()

execution_tca = Table(
    "execution_tca", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("book", String(128), nullable=False, index=True),
    Column("created_at", DateTime(timezone=True), nullable=False, index=True),
    Column("parent_client_id", String(128), nullable=False, index=True),
    Column("child_client_id", String(128), nullable=False),
    Column("broker_order_id", String(128)),
    Column("symbol", String(32), nullable=False, index=True),
    Column("side", String(4), nullable=False),
    Column("kind", String(16), nullable=False),        # limit | market
    Column("slice_no", Integer, nullable=False),
    Column("quantity", Float, nullable=False),
    Column("price", Float, nullable=False),
    Column("commission", Float, nullable=False),
    Column("arrival_mid", Float, nullable=False),
    Column("arrival_bid", Float, nullable=False),
    Column("arrival_ask", Float, nullable=False),
    Column("quote_source", String(16), nullable=False),
    Column("slice_mid", Float, nullable=False),
    Column("spread_bps", Float, nullable=False),
    Column("slippage_bps", Float, nullable=False),
    Column("slice_slippage_bps", Float, nullable=False),
    Column("cost_usd", Float, nullable=False),
    Column("latency_s", Float, nullable=False),
)


def slippage_bps(side: OrderSide, price: float, reference: float) -> float:
    """Signed cost in bps: positive = worse than ``reference`` for the trader."""
    if reference <= 0:
        return 0.0
    sign = 1.0 if side == OrderSide.BUY else -1.0
    return sign * (price - reference) / reference * 10_000


@dataclass(frozen=True)
class TcaFill:
    book: str
    parent_client_id: str
    child_client_id: str
    broker_order_id: str | None
    symbol: str
    side: str
    kind: str
    slice_no: int
    quantity: float
    price: float
    commission: float
    arrival_mid: float
    arrival_bid: float
    arrival_ask: float
    quote_source: str
    slice_mid: float
    spread_bps: float
    slippage_bps: float
    slice_slippage_bps: float
    cost_usd: float
    latency_s: float
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


def summarise(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Notional-weighted figures over ``rows`` (overall and per symbol)."""
    def agg(rs: Sequence[dict[str, Any]]) -> dict[str, Any]:
        notional = sum(r["quantity"] * r["price"] for r in rs)
        limit_notional = sum(r["quantity"] * r["price"] for r in rs if r["kind"] == "limit")

        def wavg(key: str, over: Sequence[dict[str, Any]] = rs) -> float | None:
            total = sum(r["quantity"] * r["price"] for r in over)
            if total <= 0:
                return None
            return round(sum(r[key] * r["quantity"] * r["price"] for r in over) / total, 3)

        # A row with no quote has no spread to report: a zero would flatter the average.
        quoted = [r for r in rs if r.get("quote_source") != "none"]

        return {
            "fills": len(rs),
            "orders": len({r["parent_client_id"] for r in rs}),
            "notional": round(notional, 2),
            "avg_slippage_bps": wavg("slippage_bps"),
            "avg_slice_slippage_bps": wavg("slice_slippage_bps", quoted),
            "avg_spread_bps": wavg("spread_bps", quoted),
            "limit_fill_share": round(limit_notional / notional, 4) if notional > 0 else None,
            "cost_usd": round(sum(r["cost_usd"] for r in rs), 2),
            "commission": round(sum(r["commission"] for r in rs), 2),
        }

    by_symbol: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_symbol.setdefault(r["symbol"], []).append(r)
    return {**agg(rows), "by_symbol": {s: agg(rs) for s, rs in sorted(by_symbol.items())}}


class TcaStore:
    """Writes and reads ``execution_tca`` in the trading database."""

    def __init__(self, url: str | None = None, engine: Engine | None = None,
                 book: str = "default") -> None:
        if engine is None:
            from trading_ai.storage.store import refuse_unusable, resolve_database_url
            url = resolve_database_url(url)
            refuse_unusable(url)
            engine = create_engine(url)
        self.engine = engine
        self.book = book
        metadata.create_all(self.engine)

    def record(self, fill: TcaFill) -> int:
        with self.engine.begin() as conn:
            res = conn.execute(insert(execution_tca).values(**asdict(fill)))
            key = res.inserted_primary_key
            return int(key[0]) if key else 0

    def recent(self, limit: int = 100, symbol: str | None = None,
               book: str | None = None) -> list[dict[str, Any]]:
        t = execution_tca
        q = select(t).where(t.c.book == (book or self.book))
        if symbol:
            q = q.where(t.c.symbol == symbol)
        q = q.order_by(desc(t.c.id)).limit(limit)
        with self.engine.connect() as conn:
            return [dict(r._mapping) for r in conn.execute(q)]

    def summary(self, days: int | None = 30, book: str | None = None) -> dict[str, Any]:
        t = execution_tca
        q = select(t).where(t.c.book == (book or self.book))
        if days is not None:
            q = q.where(t.c.created_at >= datetime.now(UTC) - timedelta(days=days))
        with self.engine.connect() as conn:
            rows = [dict(r._mapping) for r in conn.execute(q)]
        return {"days": days, **summarise(rows)}
