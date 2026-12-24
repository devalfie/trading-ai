"""
Backtest / paper / live parity (phase 2 WS2 acceptance check).

The simulator replays the production DecisionEngine through the live loop
itself (TradingService.run_cycle). On one synthetic tape it must send exactly the
orders the paper loop sends, and every entry must be the order decide() sized.
"""

from __future__ import annotations

import pandas as pd
import pytest

from tests.conftest import make_ohlcv
from trading_ai.brokers.paper import CommissionModel, PaperBroker
from trading_ai.core.models import Order, TimeFrame
from trading_ai.engine.decision_engine import Decision, DecisionEngine, EngineConfig
from trading_ai.engine.signal_generator import GeneratorConfig, SignalGenerator
from trading_ai.sim import (
    FixedSlippage,
    OrderRecord,
    SimClock,
    SimRunner,
    TapeProvider,
    sim_service,
)

SYMBOL = "SYM"
WARMUP = 200
HISTORY = 400
CAPITAL = 100_000.0


@pytest.fixture(scope="module")
def tape() -> dict[str, pd.DataFrame]:
    return {SYMBOL: make_ohlcv(320, seed=7, volatility=0.02)}


def _costs() -> tuple[CommissionModel, FixedSlippage]:
    return CommissionModel(pct_fee=0.0005), FixedSlippage(bps=2.0)


def _engine(broker, clock, decisions: list[tuple[pd.Timestamp, Decision]] | None = None,
            ) -> DecisionEngine:
    gen = SignalGenerator(SYMBOL, config=GeneratorConfig(min_composite_score=0.05))
    engine = DecisionEngine(broker, {SYMBOL: gen},
                            config=EngineConfig(primary_timeframe=TimeFrame.D1),
                            initial_capital=CAPITAL, clock=clock)
    if decisions is not None:
        inner = engine.decide

        def spy(symbol, df, **kw):
            d = inner(symbol, df, **kw)
            decisions.append((clock(), d))
            return d

        engine.decide = spy  # type: ignore[method-assign]
    return engine


def _sim(tape, **kw) -> list[OrderRecord]:
    commission, slippage = _costs()
    runner = SimRunner(_engine, initial_capital=CAPITAL, commission=commission,
                       slippage=slippage, warmup_bars=WARMUP, max_history=HISTORY,
                       # The plain loop here has no checks between bars; with them
                       # is test_live_matches_backtest.
                       intraday_exits=False, **kw)
    result = runner.run(tape)
    assert not result.errors
    return result.orders


def _paper_loop(tape) -> list[OrderRecord]:
    """`trading-ai run --broker paper`: TradingService over a PaperBroker, same tape."""
    commission, slippage = _costs()
    df = tape[SYMBOL]
    clock = SimClock(df.index[0])
    broker = PaperBroker(CAPITAL, commission=commission, slippage=slippage)
    broker.connect()
    orders: list[OrderRecord] = []
    submit = broker.submit_order

    def recording_submit(order: Order) -> Order:
        try:
            return submit(order)
        finally:
            orders.append(OrderRecord.from_order(order, clock.now()))

    broker.submit_order = recording_submit  # type: ignore[method-assign]
    engine = _engine(broker, clock.now)
    service = sim_service(engine, TapeProvider(tape, max_bars=HISTORY), clock.now,
                          TimeFrame.D1, history_days=800)
    for ts in df.index[WARMUP:]:
        clock.set(ts)
        report = service.run_cycle([SYMBOL], now=clock.now())
        assert all(r.status in ("signal", "no signal") for r in report.results)
    return orders


def test_sim_sends_the_same_orders_as_the_paper_loop(tape):
    sim, paper = _sim(tape), _paper_loop(tape)
    assert len(sim) >= 4, "tape should make the engine trade"
    assert [o.key() for o in sim] == [o.key() for o in paper]
    assert [o.price for o in sim] == pytest.approx([o.price for o in paper])
    assert [o.notes for o in sim] == [o.notes for o in paper]


def test_sim_is_deterministic(tape):
    assert _sim(tape) == _sim(tape)


def test_every_entry_is_the_order_decide_sized(tape):
    decisions: list[tuple[pd.Timestamp, Decision]] = []
    commission, slippage = _costs()
    runner = SimRunner(lambda b, c: _engine(b, c, decisions),
                       initial_capital=CAPITAL, commission=commission, slippage=slippage,
                       warmup_bars=WARMUP, max_history=HISTORY)
    result = runner.run(tape)
    sized = {(t, d.order.side.value, round(d.order.quantity, 8))
             for t, d in decisions if d.order is not None}
    entries = [o for o in result.orders if o.notes.startswith("confidence=")]
    assert entries
    for o in entries:
        assert (o.time, o.side, o.quantity) in sized


def test_next_open_fills_use_the_following_bar(tape):
    df = tape[SYMBOL]
    orders = _sim(tape, fill_timing="next_open")
    assert orders
    for o in orders:
        if o.status != "filled":
            continue
        nxt = df.index.searchsorted(o.time, side="right")
        open_ = float(df["open"].iloc[nxt])
        slip = open_ * 2.0 / 10_000
        assert o.price == pytest.approx(open_ + slip if o.side == "buy" else open_ - slip)
