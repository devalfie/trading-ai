"""
P&L attribution: where the money came from, by strategy, symbol and long/short,
with commissions as their own line.

Everything is computed in ``Decimal`` from one replay of the book's fills, and
the report carries a ``reconciles`` flag: the per-strategy nets, the
per-symbol nets and the per-direction nets must each sum to the book total
within one cent. If they ever don't, the report says so rather than hiding it.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.engine import Engine

from trading_ai.governance.ledger import ZERO, Book, Fill, latest_marks, load_fills

CENT = Decimal("0.01")


def _money(x: Decimal) -> float:
    return float(x.quantize(CENT))


def _snapshot(book: Book, marks: Mapping[str, Decimal] | None) -> dict[tuple[str, str, str], tuple[Decimal, Decimal, int]]:
    """Per bucket: (cumulative net value incl. open positions, commissions, fills)."""
    un = book.unrealised(marks)
    out = {k: (b.realised - b.commission + un.get(k, ZERO), b.commission, b.fills)
           for k, b in book.buckets.items()}
    for k, v in un.items():
        out.setdefault(k, (v, ZERO, 0))
    return out


def attribute(fills: list[Fill], marks: Mapping[str, Decimal] | None = None,
              since: datetime | None = None) -> dict[str, Any]:
    """
    Pure. ``since`` limits the report to P&L earned after that moment: the
    book is replayed from the start (to know positions and costs basis), and
    each bucket's P&L at ``since`` is subtracted.
    """
    book = Book()
    i = 0
    while since is not None and i < len(fills) and fills[i].timestamp < since:
        book.apply(fills[i])
        i += 1
    before = _snapshot(book, None)
    for f in fills[i:]:
        book.apply(f)
    after = _snapshot(book, marks)

    rows: list[dict[str, Any]] = []
    by_strategy: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    by_symbol: dict[str, Decimal] = defaultdict(Decimal)
    by_direction: dict[str, Decimal] = defaultdict(Decimal)
    total = ZERO
    for key in sorted(set(before) | set(after)):
        v1, c1, n1 = after.get(key, (ZERO, ZERO, 0))
        v0, c0, n0 = before.get(key, (ZERO, ZERO, 0))
        net, commission, fills_n = v1 - v0, c1 - c0, n1 - n0
        gross = net + commission
        if net == 0 and commission == 0 and fills_n == 0:
            continue
        sid, sym, direction = key
        rows.append({"strategy_id": sid, "symbol": sym, "direction": direction,
                     "gross_pnl": _money(gross), "commission": _money(commission),
                     "net_pnl": _money(net), "fills": fills_n})
        agg = by_strategy[sid]
        agg["gross_pnl"] += gross
        agg["commission"] += commission
        agg["net_pnl"] += net
        agg["long"] += net if direction == "long" else ZERO
        agg["short"] += net if direction == "short" else ZERO
        by_symbol[sym] += net
        by_direction[direction] += net
        total += net

    def sums_ok(parts: Mapping[str, Any], pick: Any) -> bool:
        return abs(sum((pick(v) for v in parts.values()), ZERO) - total) <= CENT

    reconciles = (sums_ok(by_strategy, lambda v: v["net_pnl"])
                  and sums_ok(by_symbol, lambda v: v)
                  and sums_ok(by_direction, lambda v: v))
    return {
        "since": since,
        "total_net_pnl": _money(total),
        "total_commission": _money(sum((v["commission"] for v in by_strategy.values()), ZERO)),
        "by_strategy": [{"strategy_id": sid, **{k: _money(v) for k, v in agg.items()}}
                        for sid, agg in sorted(by_strategy.items())],
        "by_symbol": [{"symbol": k, "net_pnl": _money(v)} for k, v in sorted(by_symbol.items())],
        "by_direction": [{"direction": k, "net_pnl": _money(v)} for k, v in sorted(by_direction.items())],
        "rows": rows,
        "reconciles": reconciles,
    }


def attribute_book(engine: Engine, book: str, since: datetime | None = None) -> dict[str, Any]:
    return attribute(load_fills(engine, book), latest_marks(engine, book), since)
