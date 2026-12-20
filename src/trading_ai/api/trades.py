"""
trading_ai.api.trades
=====================
Where the API gets completed trades from.

Today the engine keeps no trade log, so the default source rebuilds
round-trip trades from the broker's fill history (PaperBroker exposes
`.fills`). When trades are saved to a database, implement TradeSource
over that store and pass it to create_app().
"""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from trading_ai.core.models import Fill, OrderSide, Trade


class TradeSource(Protocol):
    def list_trades(self) -> list[Trade]:
        """Return completed trades, any order."""
        ...


@dataclass
class _Lot:
    side: OrderSide
    quantity: float
    price: float
    time: datetime
    commission_per_unit: float


def trades_from_fills(fills: list[Fill]) -> list[Trade]:
    """
    Pair fills into completed trades, first-in first-out per symbol.

    A fill on the opposite side of an open lot closes it (fully or partly)
    and produces one Trade per lot it closes. Any quantity left over opens
    a new lot in the fill's direction (e.g. flipping long → short).
    Commission is split pro rata by quantity. Slippage is already in the
    fill prices, so Trade.slippage is 0.
    """
    open_lots: dict[str, deque[_Lot]] = defaultdict(deque)
    trades: list[Trade] = []

    for fill in sorted(fills, key=lambda f: f.timestamp):
        lots = open_lots[fill.symbol]
        remaining = fill.quantity
        fill_comm_per_unit = fill.commission / fill.quantity if fill.quantity else 0.0
        n = 0

        while remaining > 1e-12 and lots and lots[0].side != fill.side:
            lot = lots[0]
            qty = min(lot.quantity, remaining)
            trades.append(Trade(
                trade_id=f"{fill.fill_id}-{n}",
                symbol=fill.symbol,
                side=lot.side,
                quantity=qty,
                entry_price=lot.price,
                exit_price=fill.price,
                entry_time=lot.time,
                exit_time=fill.timestamp,
                commission=qty * (lot.commission_per_unit + fill_comm_per_unit),
                slippage=0.0,
            ))
            n += 1
            lot.quantity -= qty
            remaining -= qty
            if lot.quantity <= 1e-12:
                lots.popleft()

        if remaining > 1e-12:
            lots.append(_Lot(fill.side, remaining, fill.price, fill.timestamp, fill_comm_per_unit))

    return trades


class BrokerFillsTradeSource:
    """Rebuild trades from `broker.fills` if the broker keeps them in memory."""

    def __init__(self, broker: Any) -> None:
        self._broker = broker

    def list_trades(self) -> list[Trade]:
        fills = getattr(self._broker, "fills", None)
        if fills is None:
            return []  # e.g. AlpacaBroker: no fill history yet — see module docstring
        return trades_from_fills(list(fills))
