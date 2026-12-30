"""Sell-only stop/target checks between bar closes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pandas as pd
import pytest

from tests.unit.test_limits import _engine
from tests.unit.test_runtime_service import CAL, FakeClock, ny
from trading_ai.core.models import Order, OrderSide, OrderStatus, OrderType, TimeFrame
from trading_ai.engine.exits import ExitConfig, ExitManager
from trading_ai.runtime.service import ServiceConfig, TradingService

OPEN = ny(2026, 12, 21, 11)


class Minutes:
    """1-minute bars whose last close and time the test controls."""

    def __init__(self, clock: FakeClock, price: float = 100.0, age: float = 0.0) -> None:
        self.clock, self.price, self.age = clock, price, age
        self.calls: list[TimeFrame] = []

    def get_bars(self, symbol: str, tf: TimeFrame, start: datetime, end: datetime) -> pd.DataFrame:
        self.calls.append(tf)
        at = self.clock.now() - timedelta(seconds=self.age)
        return pd.DataFrame({"close": [self.price]}, index=pd.DatetimeIndex([at]))


def setup(now: datetime = OPEN, stop: float = 95.0, **kw: Any):
    clock = FakeClock(now)
    provider = Minutes(clock, **kw)
    engine, broker = _engine()
    broker.set_price("AAPL", 100.0)
    broker.submit_order(Order("AAPL", OrderSide.BUY, 1.0, OrderType.MARKET))
    engine.exits.set_levels("AAPL", OrderSide.BUY, 100.0, stop, 120.0)
    svc = TradingService(engine, provider, config=ServiceConfig(timeframe=TimeFrame.H1),
                         calendar=CAL, clock=clock.now, monotonic=clock.monotonic,
                         sleep=clock.advance)
    return svc, broker, provider, clock


def check(svc: TradingService, clock: FakeClock, seconds: float = 60) -> list[str]:
    clock.advance(seconds)
    return svc.check_exits_between_bars()


@pytest.mark.parametrize("price", [90.0, 125.0])
def test_sells_on_the_second_crossing_quote(price: float) -> None:
    svc, broker, _, clock = setup(price=price)
    svc.engine.exits.config = ExitConfig(intraday_targets=True)
    assert check(svc, clock) == []
    assert check(svc, clock) == ["AAPL"]
    assert broker.get_positions() == []
    assert check(svc, clock) == []                       # never sells twice


def test_a_target_waits_for_the_close_by_default() -> None:
    svc, broker, _, clock = setup(price=125.0)
    assert check(svc, clock) == []
    assert check(svc, clock) == []
    assert broker.get_positions()


def test_one_bad_print_does_not_sell() -> None:
    svc, broker, provider, clock = setup(price=1.0)
    check(svc, clock)
    provider.price = 100.0
    check(svc, clock)
    provider.price = 1.0
    assert check(svc, clock) == []
    assert len(broker.get_positions()) == 1


def test_the_same_trade_twice_does_not_confirm() -> None:
    svc, _, provider, clock = setup(price=90.0)
    check(svc, clock)
    provider.age = 60.0                                  # same timestamp as before
    assert check(svc, clock) == []


@pytest.mark.parametrize("kw", [{"age": 600.0}, {"price": float("nan")}, {"price": 0.0}])
def test_stale_or_unusable_quotes_are_ignored(kw: dict[str, float]) -> None:
    svc, broker, _, clock = setup(**{"price": 90.0, **kw})
    assert check(svc, clock) == check(svc, clock) == []
    assert len(broker.get_positions()) == 1


def test_closed_market_makes_no_calls() -> None:
    svc, _, provider, clock = setup(now=ny(2026, 12, 25, 11), price=90.0)
    assert check(svc, clock) == [] and provider.calls == []


def test_needs_the_lease() -> None:
    svc, _, provider, clock = setup(price=90.0)
    svc.lease = type("Lost", (), {"held": False})()
    assert check(svc, clock) == check(svc, clock) == [] and provider.calls == []


def test_an_open_closing_order_blocks_a_second_sale(monkeypatch: pytest.MonkeyPatch) -> None:
    svc, broker, _, clock = setup(price=90.0)
    pending = Order("AAPL", OrderSide.SELL, 1.0, OrderType.MARKET, status=OrderStatus.SUBMITTED)
    monkeypatch.setattr(broker, "get_open_orders", lambda symbol=None: [pending])
    check(svc, clock)
    check(svc, clock)
    assert len(broker.get_positions()) == 1


def test_broker_quotes_are_preferred() -> None:
    svc, broker, provider, clock = setup(price=100.0)
    broker.get_latest_quotes = lambda symbols: {s: (90.0, clock.now()) for s in symbols}
    check(svc, clock)
    assert check(svc, clock) == ["AAPL"] and provider.calls == []


def test_does_not_move_a_trailing_stop() -> None:
    svc, _, provider, clock = setup(price=110.0)
    svc.engine.exits.config = ExitConfig(trailing_pct=0.05)
    svc.engine.exits.set_levels("AAPL", OrderSide.BUY, 100.0, 95.0, None)
    check(svc, clock)
    assert svc.engine.exits.levels("AAPL").best_price == 100.0


def test_run_forever_checks_stops_without_opening_anything() -> None:
    svc, broker, provider, clock = setup(price=90.0)
    svc.start()
    svc.scheduler.due = lambda now: []                   # no bar closes in this window
    svc.scheduler.next_wakeup = lambda: None
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock.advance(seconds)
        if len(sleeps) >= 8:
            svc.stop()

    svc._sleep = sleep
    svc.run_forever()
    assert broker.get_positions() == []
    assert set(provider.calls) == {TimeFrame.M1}


def test_interval_setting() -> None:
    assert ExitConfig.from_env({}).check_seconds == 60
    assert ExitConfig.from_env({"TRADING_EXIT_CHECK_SECONDS": "0"}).check_seconds == 0
    for bad in ("5", "-1", "nan"):
        with pytest.raises(ValueError):
            ExitConfig.from_env({"TRADING_EXIT_CHECK_SECONDS": bad})


def test_new_entry_forgets_an_unconfirmed_crossing() -> None:
    exits = ExitManager()
    now = datetime(2026, 12, 21, 16, tzinfo=UTC)
    exits.set_levels("AAPL", OrderSide.BUY, 100.0, 95.0, None)
    exits._unconfirmed["AAPL"] = ("stop-loss", now)
    exits.set_levels("AAPL", OrderSide.BUY, 100.0, 95.0, None)
    assert exits._unconfirmed == {}


def test_start_up_sells_what_fell_past_its_stop_while_off() -> None:
    """Before the first cycle can buy anything."""
    svc, broker, _, _ = setup(price=90.0)
    broker.set_price("AAPL", 90.0)
    svc.start()
    assert broker.get_positions() == []


def test_start_up_without_the_lease_sells_nothing() -> None:
    svc, broker, _, _ = setup(price=90.0)
    broker.set_price("AAPL", 90.0)
    svc.lease = type("Lost", (), {"held": False})()
    svc.start()
    assert len(broker.get_positions()) == 1
