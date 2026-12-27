"""Unit tests for the simulation core (trading_ai.sim)."""

from __future__ import annotations

from datetime import UTC, datetime

import pandas as pd
import pytest

from trading_ai.core.models import Order, OrderSide, OrderType
from trading_ai.sim import FixedSlippage, SimBroker, SimClock, TapeProvider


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


def test_tape_provider_never_serves_the_future():
    idx = pd.date_range("2024-01-01", periods=10, freq="D", tz="UTC")
    df = pd.DataFrame({"open": range(10), "high": range(10), "low": range(10),
                       "close": range(10), "volume": range(10)}, index=idx, dtype=float)
    p = TapeProvider({"X": df}, max_bars=3)
    out = p.get_bars("X", None, start=datetime(2024, 1, 1), end=datetime(2024, 1, 5))
    assert list(out.index) == list(idx[2:5])           # naive UTC end, trimmed to 3
    assert p.get_bars("NOPE").empty
    assert len(p.tape["X"]) == 10                      # the full tape stays available


def test_sim_clock_normalises_to_utc():
    c = SimClock(pd.Timestamp("2024-01-02 09:30"))
    assert c.now() == datetime(2024, 1, 2, 9, 30, tzinfo=UTC)


class _Idle:
    symbols = ["X"]

    def __init__(self, broker):
        self.broker = broker

    def heartbeat(self, max_age_seconds=None):
        pass

    def on_bar(self, sym, df):
        return None

    def check_exits(self):
        return []

    def sync_broker_stops(self):
        return 0

    def check_risk(self):
        return None

    def reconcile(self):
        pass


def test_runner_replays_a_tape_longer_than_max_history():
    from trading_ai.sim import SimRunner

    idx = pd.date_range("2024-01-01", periods=30, freq="D", tz="UTC")
    df = pd.DataFrame({c: 100.0 for c in ("open", "high", "low", "close", "volume")}, index=idx)

    res = SimRunner(lambda b, c: _Idle(b), warmup_bars=5, max_history=10).run({"X": df})
    assert len(res.equity) == 25 and not res.errors


def test_engine_day_limits_follow_the_sim_clock():
    """Breaker and gate count per simulated day, not per wall-clock day."""
    from trading_ai.engine.decision_engine import DecisionEngine

    clock = SimClock(datetime(2008, 10, 6, 21, tzinfo=UTC))
    b = SimBroker(100_000, clock=clock.now)
    b.connect()
    eng = DecisionEngine(b, {}, clock=clock.now)
    eng.breaker.update(100_000)
    assert eng.breaker.update(98_000) is None          # -2% on the day
    clock.set(datetime(2008, 10, 7, 21, tzinfo=UTC))
    eng.breaker.update(98_000)                         # new simulated day starts here
    assert eng.breaker.update(95_600) is None          # -2.4% today; -4.4% since day one
    assert eng.breaker.state()["day_start_equity"] == 98_000


def test_intraday_stock_replay_gets_the_full_history():
    from trading_ai.core.models import TimeFrame
    from trading_ai.sim import SimRunner

    # Market hours only: 13 half-hour bars a day, weekdays.
    days = pd.bdate_range("2024-01-01", periods=60, tz="UTC")
    idx = pd.DatetimeIndex([d + pd.Timedelta(hours=14.5, minutes=30 * i)
                            for d in days for i in range(13)])
    df = pd.DataFrame({c: 100.0 for c in ("open", "high", "low", "close", "volume")}, index=idx)
    seen: list[int] = []

    class _Idle:
        symbols = ["X"]

        def __init__(self, broker):
            self.broker = broker

        def on_bar(self, sym, bars):
            seen.append(len(bars))

        def check_exits(self):
            return []

        def __getattr__(self, name):        # everything else the service calls
            return lambda *a, **k: None

    SimRunner(lambda broker, clock: _Idle(broker), timeframe=TimeFrame.M30,
              warmup_bars=500, max_history=400).run({"X": df})
    assert seen and set(seen) == {400}


def test_replay_pays_the_paper_sweep_on_idle_cash_only_when_asked():
    from trading_ai.sim import SimRunner

    index = pd.date_range("2025-01-06", periods=30, freq="B", tz="UTC")
    df = pd.DataFrame({c: 100.0 for c in ("open", "high", "low", "close")}
                      | {"volume": 1e6}, index=index)
    fund = pd.Series([100 * 1.0002 ** i for i in range(30)], index=index)

    def replay(**kwargs):
        return SimRunner(lambda b, c: _Idle(b), warmup_bars=5, max_history=10,
                         **kwargs).run({"X": df}).equity

    plain, swept = replay(), replay(sweep_closes=fund)
    assert (plain == 100_000).all()
    # 95% of the account (the sweep keeps 5% back) earns 2 bps each finished day.
    days = len(swept) - 1
    # Compare the interest alone: beside $100,000 any tolerance would hide it.
    bought = 95_000 * 0.0002                          # 2 bps for moving into the fund, once
    assert swept.iloc[-1] - 100_000 == pytest.approx(95_000 * 0.0002 * (days - 1) - bought, rel=0.05)
