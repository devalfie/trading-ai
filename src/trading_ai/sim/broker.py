"""Simulation broker: the paper broker with deterministic costs and sim time."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime

from trading_ai.brokers.paper import CommissionModel, PaperBroker, SlippageModel
from trading_ai.core.models import Fill, Order, OrderType


@dataclass
class FixedSlippage(SlippageModel):
    """Deterministic slippage: always ``bps`` basis points against the trader (market orders)."""
    bps: float = 0.0

    def calculate(self, price: float, order_type: OrderType, seed: int | None = None) -> float:
        if order_type != OrderType.MARKET:
            return 0.0
        return price * self.bps / 10_000


class SimBroker(PaperBroker):
    """
    :class:`PaperBroker` for replays.

    * Costs are deterministic (``FixedSlippage``), so two runs on one tape match exactly.
    * Orders, fills and the equity curve carry simulated timestamps.
    * :meth:`set_exec_price` sets the price the *next* market fills use, while
      :meth:`set_price` stays the mark the engine sizes and checks exits with.
      Without an exec price, fills happen at the mark (what the paper loop does).
    * ``on_submit`` sees every order the engine sends, filled or rejected.
    """

    def __init__(
        self,
        initial_capital: float = 100_000.0,
        commission: CommissionModel | None = None,
        slippage: SlippageModel | None = None,
        clock: Callable[[], datetime] | None = None,
        on_submit: Callable[[Order], None] | None = None,
    ) -> None:
        super().__init__(
            initial_capital=initial_capital,
            commission=commission or CommissionModel(pct_fee=0.0),
            slippage=slippage or FixedSlippage(),
        )
        self._clock = clock
        self._exec: dict[str, float] = {}
        self.on_submit = on_submit

    def set_exec_price(self, symbol: str, price: float | None) -> None:
        if price is None:
            self._exec.pop(symbol, None)
        else:
            self._exec[symbol] = price

    def submit_order(self, order: Order) -> Order:
        exec_px = self._exec.get(order.symbol)
        mark = self._prices.get(order.symbol)
        if exec_px is not None:
            self.set_price(order.symbol, exec_px)
        try:
            out = super().submit_order(order)
        finally:
            if exec_px is not None and mark is not None:
                self.set_price(order.symbol, mark)
            if self._clock is not None:
                order.submitted_at = self._clock()
            if self.on_submit is not None:
                self.on_submit(order)
        return out

    def _execute_fill(self, order: Order, fill_price: float, fill_qty: float) -> Fill:
        fill = super()._execute_fill(order, fill_price, fill_qty)
        if self._clock is None:
            return fill
        now = self._clock()
        stamped = replace(fill, timestamp=now)   # Fill is frozen
        with self._lock:
            for i in range(len(self._fills) - 1, -1, -1):
                if self._fills[i] is fill:
                    self._fills[i] = stamped
                    break
        order.filled_at = now
        return stamped

    def record_equity(self) -> None:
        """Append the current equity at sim time (the paper broker stamps wall time)."""
        if self._clock is None:
            self._record_equity()
            return
        with self._lock:
            self._equity_curve.append((self._clock(), self._calculate_equity()))
