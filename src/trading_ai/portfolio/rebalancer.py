"""
Rebalancer: target weights − current book → a list of orders.

* **No-trade band:** a symbol whose weight is within ``band`` of its target
  is left alone (avoids paying costs for churn). A full exit (target 0) is
  always sent when ``always_close`` is on, so risk can always be cut.
* **Turnover cap:** if the total |Δweight| exceeds ``max_turnover``, every
  trade is scaled by the same factor (partial move towards the target).
* **Rounding:** whole shares unless ``fractional``; quantities are rounded
  *towards zero*, so rounding can never make a position larger than asked.
  Orders below ``min_notional`` are dropped.

Sells are listed before buys so cash from sales is available first.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from trading_ai.core.models import OrderSide, Position


@dataclass(frozen=True)
class RebalanceOrder:
    symbol: str
    side: OrderSide
    quantity: float
    price: float
    current_weight: float
    target_weight: float

    @property
    def notional(self) -> float:
        return self.quantity * self.price


def signed_qty(position: Position) -> float:
    return position.quantity if position.side == OrderSide.BUY else -position.quantity


def current_weights(positions: Iterable[Position], equity: float,
                    prices: Mapping[str, float] | None = None) -> dict[str, float]:
    """Signed weight per symbol (uses ``prices`` first, then last/entry price)."""
    if equity <= 0:
        return {}
    prices = prices or {}
    out: dict[str, float] = {}
    for p in positions:
        px = prices.get(p.symbol) or p.last_price or p.avg_entry_price
        out[p.symbol] = out.get(p.symbol, 0.0) + signed_qty(p) * px / equity
    return out


@dataclass(frozen=True)
class Rebalancer:
    band: float = 0.01              # |Δw| below this: no trade
    max_turnover: float | None = None
    min_notional: float = 1.0
    fractional: bool = False
    always_close: bool = True

    def plan(self, targets: Mapping[str, float], positions: Iterable[Position],
             equity: float, prices: Mapping[str, float]) -> list[RebalanceOrder]:
        if equity <= 0:
            return []
        pos_list = list(positions)
        held = {p.symbol: signed_qty(p) for p in pos_list}
        cur = current_weights(pos_list, equity, prices)

        deltas: dict[str, float] = {}
        for sym in sorted(set(targets) | set(cur)):
            tgt = float(targets.get(sym, 0.0))
            now = cur.get(sym, 0.0)
            delta = tgt - now
            closing = self.always_close and tgt == 0.0 and held.get(sym, 0.0) != 0.0
            if abs(delta) < self.band and not closing:
                continue
            if delta != 0.0:
                deltas[sym] = delta

        scale = 1.0
        turnover = sum(abs(d) for d in deltas.values())
        if self.max_turnover is not None and turnover > self.max_turnover > 0:
            scale = self.max_turnover / turnover

        orders: list[RebalanceOrder] = []
        for sym, delta in deltas.items():
            price = prices.get(sym)
            if not price or price <= 0:
                continue
            tgt = float(targets.get(sym, 0.0))
            closing = self.always_close and tgt == 0.0 and scale == 1.0
            if closing and sym in held:
                qty = -held[sym]                             # exact flat, no rounding dust
            else:
                qty = delta * scale * equity / price
                if not self.fractional:
                    # Nudge before truncating so 49.999999 (float noise) becomes 50.
                    qty = float(math.trunc(qty + math.copysign(1e-9, qty)))
            if qty == 0.0 or abs(qty) * price < self.min_notional:
                continue
            orders.append(RebalanceOrder(
                symbol=sym, side=OrderSide.BUY if qty > 0 else OrderSide.SELL,
                quantity=abs(qty), price=float(price),
                current_weight=cur.get(sym, 0.0), target_weight=tgt))
        orders.sort(key=lambda o: (o.side != OrderSide.SELL, o.symbol))
        return orders
