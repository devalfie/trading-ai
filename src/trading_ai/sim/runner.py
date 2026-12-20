"""Replay a tape through the live engine."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

import pandas as pd

from trading_ai.core.models import Order
from trading_ai.sim.broker import SimBroker
from trading_ai.sim.clock import EngineClockShim, SimClock
from trading_ai.sim.cycle import run_cycle

FillTiming = Literal["close", "next_open"]


@dataclass(frozen=True)
class OrderRecord:
    """One order the engine sent, in a form two runs can compare exactly."""
    time:     datetime
    symbol:   str
    side:     str
    quantity: float
    status:   str
    price:    float | None
    notes:    str

    @classmethod
    def from_order(cls, order: Order, time: datetime) -> OrderRecord:
        return cls(
            time=time, symbol=order.symbol, side=order.side.value,
            quantity=round(float(order.quantity), 8), status=order.status.value,
            price=None if order.filled_price is None else round(float(order.filled_price), 8),
            notes=order.notes or "",
        )

    def key(self) -> tuple[Any, ...]:
        """Identity for parity checks (what was traded, when, how much)."""
        return (self.time, self.symbol, self.side, self.quantity, self.status)


@dataclass
class SimResult:
    orders: list[OrderRecord] = field(default_factory=list)
    equity: pd.Series = field(default_factory=lambda: pd.Series(dtype=float))
    signals: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def total_return(self) -> float:
        if len(self.equity) < 2 or self.equity.iloc[0] == 0:
            return 0.0
        return float(self.equity.iloc[-1] / self.equity.iloc[0] - 1)


class SimRunner:
    """
    Drive a ``DecisionEngine`` over historical bars exactly as the live loop does.

    Parameters
    ----------
    engine_factory : ``f(broker) -> DecisionEngine``. The runner builds the broker
                     (a :class:`SimBroker` on the runner's clock) and hands it over,
                     so the engine and its generators are fresh for every run.
    initial_capital, commission, slippage : passed to :class:`SimBroker`.
    fill_timing    : "close" fills at the bar's close, exactly like the paper loop
                     (optimistic). "next_open" fills at the next bar's open, which
                     is closer to what a live market order after the bar gets.
    warmup_bars    : bars of history before the first cycle.
    max_history    : bars handed to the engine each cycle (the live loop fetches a
                     rolling window too). ``None`` = everything so far.
    """

    def __init__(
        self,
        engine_factory: Callable[[SimBroker], Any],
        *,
        initial_capital: float = 100_000.0,
        commission: Any = None,
        slippage: Any = None,
        fill_timing: FillTiming = "close",
        warmup_bars: int = 200,
        max_history: int | None = 500,
    ) -> None:
        self._factory = engine_factory
        self._capital = initial_capital
        self._commission = commission
        self._slippage = slippage
        self._timing = fill_timing
        self._warmup = warmup_bars
        self._max_history = max_history

    def run(self, tape: dict[str, pd.DataFrame]) -> SimResult:
        if not tape:
            return SimResult()
        index = sorted(set().union(*(df.index for df in tape.values())))
        clock = SimClock(index[0])
        result = SimResult()

        def record(order: Order) -> None:
            result.orders.append(OrderRecord.from_order(order, clock.now()))

        broker = SimBroker(self._capital, self._commission, self._slippage,
                           clock=clock.now, on_submit=record)
        broker.connect()
        engine = self._factory(broker)
        shim = EngineClockShim(engine, clock)

        last = len(index) - (1 if self._timing == "next_open" else 0)
        curve: list[tuple[datetime, float]] = []
        for i in range(self._warmup, last):
            ts = index[i]
            clock.set(ts)
            frames: dict[str, pd.DataFrame] = {}
            for sym, df in tape.items():
                hist = df.loc[:ts]
                if hist.empty or hist.index[-1] != ts:
                    continue  # no bar for this symbol at this time
                if self._max_history:
                    hist = hist.iloc[-self._max_history:]
                frames[sym] = hist
                if self._timing == "next_open":
                    nxt = df.index.searchsorted(ts, side="right")
                    broker.set_exec_price(
                        sym, float(df["open"].iloc[nxt]) if nxt < len(df) else None)
            shim.before()
            cycle = run_cycle(engine, broker, frames)
            shim.after()
            result.signals += len(cycle.signals)
            result.errors += [f"{ts} {s}: {e}" for s, e in cycle.errors.items()]
            broker.record_equity()
            curve.append((clock.now(), broker.get_account().equity))

        result.equity = pd.Series([v for _, v in curve], index=[t for t, _ in curve], dtype=float)
        return result
