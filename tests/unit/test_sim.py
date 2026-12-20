"""Unit tests for the simulation core (trading_ai.sim)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from trading_ai.core.models import Order, OrderSide, OrderType
from trading_ai.sim import EngineClockShim, FixedSlippage, SimBroker, SimClock, run_cycle


def test_fixed_slippage_is_deterministic_and_market_only():
    s = FixedSlippage(bps=10)
    assert s.calculate(100.0, OrderType.MARKET) == pytest.approx(0.10)
    assert s.calculate(100.0, OrderType.LIMIT) == 0.0


def test_sim_broker_fills_at_exec_price_and_keeps_mark():
    clock = SimClock(datetime(2024, 1, 2, tzinfo=UTC))
    seen: list[Order] = []
    b = SimBroker(10_000, clock=clock.now, on_submit=seen.append)
    b.connect()
    b.set_price("X", 100.0)
    b.set_exec_price("X", 101.0)
    o = b.submit_order(Order(symbol="X", side=OrderSide.BUY, quantity=10))
    assert o.filled_price == pytest.approx(101.0)
    assert o.filled_at == clock.now() and o.submitted_at == clock.now()
    assert b.fills[-1].timestamp == clock.now()
    assert b.get_latest_price("X") == 100.0          # mark restored
    assert seen == [o]
    b.record_equity()
    assert b.equity_curve.index[-1] == clock.now()


def test_sim_broker_reports_rejected_orders_too():
    seen: list[Order] = []
    b = SimBroker(100, on_submit=seen.append)
    b.connect()
    b.set_price("X", 100.0)
    with pytest.raises(Exception):
        b.submit_order(Order(symbol="X", side=OrderSide.BUY, quantity=10))
    assert len(seen) == 1 and seen[0].status.value == "rejected"


class _Engine:
    def __init__(self):
        self._last_signal = {"X": None}
        self._signal_count_today = {"X": 3}


def test_clock_shim_maps_sim_time_onto_wall_clock():
    clock = SimClock(datetime(2024, 1, 2, tzinfo=UTC))
    eng = _Engine()
    shim = EngineClockShim(eng, clock)
    shim.before()
    assert eng._signal_count_today == {}               # new sim day resets the cap
    eng._last_signal["X"] = datetime.now(UTC)          # engine submitted an entry
    shim.after()
    clock.set(datetime(2024, 1, 4, tzinfo=UTC))
    shim.before()
    elapsed = datetime.now(UTC) - eng._last_signal["X"]
    assert abs(elapsed - timedelta(days=2)) < timedelta(seconds=5)


class _CycleEngine:
    def __init__(self, fail: bool = False):
        self.fail = fail
        self.calls: list[tuple] = []

    def on_bar(self, sym, df):
        self.calls.append(("bar", sym, len(df)))
        if self.fail:
            raise RuntimeError("boom")
        return None

    def check_exits(self):
        self.calls.append(("exits",))
        return ["X"]

    def check_risk(self):
        self.calls.append(("risk",))
        return None


def test_run_cycle_mirrors_the_live_loop_order():
    df = pd.DataFrame({"close": [1.0, 2.0]})
    b = SimBroker(1_000)
    eng = _CycleEngine()
    res = run_cycle(eng, b, {"X": df, "EMPTY": df.iloc[:0]})
    assert eng.calls == [("bar", "X", 2), ("exits",), ("risk",)]
    assert b.get_latest_price("X") == 2.0
    assert res.exits == ["X"] and res.breaker is None


def test_run_cycle_carries_on_after_a_symbol_error():
    eng = _CycleEngine(fail=True)
    res = run_cycle(eng, SimBroker(1_000), {"X": pd.DataFrame({"close": [1.0]})})
    assert res.errors == {"X": "boom"}
    assert ("exits",) in eng.calls
