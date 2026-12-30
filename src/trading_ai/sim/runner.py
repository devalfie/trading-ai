"""Replay a tape through the live engine and the live service loop."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal

import pandas as pd

from trading_ai.core.models import Order, Signal, TimeFrame
from trading_ai.engine.exits import ExitLevels, Quote
from trading_ai.portfolio.cash_sweep import CashSweep
from trading_ai.risk import policy
from trading_ai.runtime.service import ServiceConfig, TradingService
from trading_ai.sim.broker import SimBroker
from trading_ai.sim.clock import SimClock
from trading_ai.sim.tape import TapeProvider

FillTiming = Literal["close", "next_open"]
EngineFactory = Callable[[SimBroker, Callable[[], datetime]], Any]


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
    commission: float = 0.0

    @classmethod
    def from_order(cls, order: Order, time: datetime) -> OrderRecord:
        return cls(
            time=time, symbol=order.symbol, side=order.side.value,
            quantity=round(float(order.quantity), 8), status=order.status.value,
            price=None if order.filled_price is None else round(float(order.filled_price), 8),
            notes=order.notes or "",
            commission=round(float(order.commission or 0.0), 8),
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
    signal_log: list[Signal] = field(default_factory=list)

    @property
    def total_return(self) -> float:
        if len(self.equity) < 2 or self.equity.iloc[0] == 0:
            return 0.0
        return float(self.equity.iloc[-1] / self.equity.iloc[0] - 1)


def sim_service(engine: Any, provider: Any, clock: Callable[[], datetime],
                timeframe: TimeFrame, history_days: int | None = None) -> TradingService:
    """A ``TradingService`` set up for deterministic replay (no fetch thread, no sleeps)."""
    config = ServiceConfig(timeframe=timeframe, fetch_deadline=None,
                           history_days=history_days, stale_guard=False,
                           closed_bars_only=False)    # tape bars are complete
    return TradingService(engine, provider, config=config, clock=clock,
                          monotonic=lambda: 0.0, sleep=lambda _s: None)


def touched_price(levels: ExitLevels, bar: pd.Series,
                  intraday_targets: bool = True) -> float | None:
    """
    The price at which the live once-a-minute stop check would have sold during
    ``bar``, or None. A gap past a level sells at the open. A bar that reaches
    both levels counts as the stop: daily bars don't say which came first.
    """
    long = levels.side == "buy"
    opening = float(bar["open"])
    worst, best = (bar["low"], bar["high"]) if long else (bar["high"], bar["low"])
    sign = 1.0 if long else -1.0
    stop = levels.effective_stop()
    target = levels.take_profit if intraday_targets else None
    if stop is not None and policy.stop_crossed(long, opening, stop):
        return opening
    if target is not None and sign * (opening - target) >= 0:
        return opening
    if stop is not None and policy.stop_crossed(long, float(worst), stop):
        return stop
    if target is not None and sign * (float(best) - target) >= 0:
        return target
    return None


def _intraday_exits(engine: Any, broker: SimBroker, tape: dict[str, pd.DataFrame],
                    due: list[str], ts: datetime, now: datetime) -> None:
    """Sell what the live loop would have sold between bars, through its own code."""
    for sym in due:
        levels = engine.exits.levels(sym)
        if levels is None or broker.get_position(sym) is None:
            continue
        price = touched_price(levels, tape[sym].loc[ts],
                              engine.exits.config.intraday_targets)
        if price is None:
            continue
        # The live check wants two different fresh quotes past the level.
        for at in (now - timedelta(seconds=60), now):
            engine.check_exits_between_bars({sym: Quote(price, at)}, now)


def _days_spanned(tape: dict[str, pd.DataFrame], bars: int | None) -> int:
    """Calendar days needed to hold ``bars`` consecutive bars anywhere on the tape.

    Stocks trade a few hours a day, five days a week, so the number of bars in a
    stretch of time can't be worked out from the bar size alone.
    """
    longest = timedelta()
    for df in tape.values():
        if df.empty:
            continue
        n = min(bars or len(df), len(df))
        spans = df.index[n - 1:] - df.index[:len(df) - n + 1]
        longest = max(longest, spans.max().to_pytimedelta())
    return longest.days + 7     # room for a holiday before the newest bar


class SimRunner:
    """
    Replay history through ``TradingService.run_cycle`` — the live loop — with a
    fresh ``DecisionEngine`` on a :class:`SimBroker` and a :class:`SimClock`.

    Parameters
    ----------
    engine_factory : ``f(broker, clock) -> DecisionEngine``. Pass ``clock`` to
                     ``DecisionEngine(clock=...)`` so its cooldown and daily
                     entry cap follow simulated time.
    timeframe      : bar size of the tape (the service's timeframe).
    fill_timing    : "close" fills at the bar's close, like paper trading
                     (optimistic). "next_open" fills at the next bar's open.
    warmup_bars    : bars of history before the first cycle.
    max_history    : newest bars handed to the engine each cycle.
    history_days   : the service's fetch window (default: long enough for
                     ``max_history`` bars; intraday, measured on the tape).
    intraday_exits : sell when a bar's low or high crosses a stop or target, as
                     the live loop does between bars. None: whenever the engine's
                     ``ExitConfig`` has between-bar checks on (the default).
    sweep_closes   : dividend-adjusted daily closes of a T-bill fund. Given, idle
                     cash earns it through the paper account's own ``CashSweep``
                     (finished days only), as ``trading-ai run`` pays it on the
                     built-in paper account. None (the default): cash earns nothing.
    """

    def __init__(
        self,
        engine_factory: EngineFactory,
        *,
        timeframe: TimeFrame = TimeFrame.D1,
        initial_capital: float = 100_000.0,
        commission: Any = None,
        slippage: Any = None,
        fill_timing: FillTiming = "close",
        warmup_bars: int = 200,
        max_history: int | None = 500,
        history_days: int | None = None,
        intraday_exits: bool | None = None,
        sweep_closes: pd.Series | None = None,
    ) -> None:
        self._sweep_closes = sweep_closes
        self._intraday_exits = intraday_exits
        self._factory = engine_factory
        self._tf = timeframe
        self._capital = initial_capital
        self._commission = commission
        self._slippage = slippage
        self._timing = fill_timing
        self._warmup = warmup_bars
        self._max_history = max_history
        bars = max_history or 100_000
        self._explicit_history = history_days is not None
        self._history_days = history_days or max(
            1, int(timedelta(seconds=bars * timeframe.seconds * 1.6).days) + 7)

    def run(self, tape: dict[str, pd.DataFrame]) -> SimResult:
        if not tape:
            return SimResult()
        provider = TapeProvider(tape, max_bars=self._max_history)
        tape = provider.tape   # normalised (UTC, sorted), untrimmed
        index = sorted(set().union(*(df.index for df in tape.values())))
        clock = SimClock(index[0])
        history_days = self._history_days
        if not self._explicit_history and self._tf.seconds < TimeFrame.D1.seconds:
            history_days = max(history_days, _days_spanned(tape, self._max_history))
        result = SimResult()

        def record(order: Order) -> None:
            result.orders.append(OrderRecord.from_order(order, clock.now()))

        broker = SimBroker(self._capital, self._commission, self._slippage,
                           clock=clock.now, on_submit=record)
        broker.connect()
        engine = self._factory(broker, clock.now)
        service = sim_service(engine, provider, clock.now, self._tf, history_days)
        sweep = None
        if self._sweep_closes is not None:
            paid = self._sweep_closes.dropna().sort_index()
            sweep = CashSweep(broker, lambda: paid[paid.index.date < clock.now().date()],
                              state_path=None)
        intraday = self._intraday_exits
        if intraday is None:
            config = getattr(getattr(engine, "exits", None), "config", None)
            intraday = config is not None and config.check_seconds > 0

        last = len(index) - (1 if self._timing == "next_open" else 0)
        curve: list[tuple[datetime, float]] = []
        for i in range(self._warmup, last):
            ts = index[i]
            clock.set(ts)
            due = [s for s, df in tape.items() if ts in df.index]
            if intraday:
                for sym in due:        # fill at the level, not the next open
                    broker.set_exec_price(sym, None)
                _intraday_exits(engine, broker, tape, due, ts, clock.now())
                for sym in due:
                    # The live checks have marked every holding at about the
                    # close before the daily cycle sizes anything.
                    broker.set_price(sym, float(tape[sym].loc[ts, "close"]))
            if self._timing == "next_open":
                for sym in due:
                    df = tape[sym]
                    nxt = df.index.searchsorted(ts, side="right")
                    broker.set_exec_price(
                        sym, float(df["open"].iloc[nxt]) if nxt < len(df) else None)
            report = service.run_cycle(due, now=clock.now())
            result.signals += len(report.signals)
            result.signal_log += report.signals
            result.errors += [f"{ts} {r.symbol}: {r.status} {r.detail or ''}".strip()
                              for r in report.results if r.status in ("error", "timeout")]
            if sweep is not None:
                sweep.accrue()
            broker.record_equity()
            curve.append((clock.now(), broker.get_account().equity))

        result.equity = pd.Series([v for _, v in curve], index=[t for t, _ in curve], dtype=float)
        return result
