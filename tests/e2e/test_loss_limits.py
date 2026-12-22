"""
End-to-end: the risk manager's daily (2%) and weekly (5%) loss limits.

Two bugs found in PR 78 that these tests guard against:

* the risk manager read daily/weekly P&L only at the first check of each day,
  so a loss later in the day (open positions falling) was never seen;
* the daily/weekly starting equity never reset, so "daily P&L" was really P&L
  since the process started.

These tests drive the whole stack: real orders, prices that fall while
positions are open, an engine clock that moves across days and weeks, a
deposit, and a restart. The circuit breaker (``TradingLimits``) is set wide so
only the risk manager's own limits are under test.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tests.e2e.conftest import Checked
from tests.e2e.harness import PriceFeed, Stack, StackConfig
from trading_ai.core.models import SignalDirection
from trading_ai.funding import FundingLimits
from trading_ai.risk import policy
from trading_ai.risk.limits import TradingLimits

LONG = SignalDirection.LONG
SYMBOLS = ["AAPL", "MSFT", "NVDA", "GOOG"]
def _wide() -> TradingLimits:
    """Only the risk manager's 2% / 5% limits: breaker and gate out of the way."""
    return TradingLimits(daily_loss_limit_pct=0.5, max_drawdown_pct=0.9,
                         max_orders_per_minute=1000, max_orders_per_day=1000)


class Clock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: float) -> None:
        self.now += timedelta(**kw)


def _tuesday() -> datetime:
    """A Tuesday 15:00 UTC, so +1 day stays in the same week and +6 days crosses it."""
    d = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)   # 2026-12-01 is a Tuesday
    assert d.weekday() == 1
    return d


@pytest.fixture(autouse=True)
def _wide_stops_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    These tests need full-size positions that fall without hitting a stop, which
    the loss-at-stop ceiling exists to prevent. Lift it: only loss limits are
    under test.
    """
    monkeypatch.setattr(policy, "MAX_LOSS_AT_STOP", 1.0)
    monkeypatch.setattr(policy, "MAX_PORTFOLIO_HEAT", 1.0)
    # Same for the breaker's ceilings: WIDE is meant to move it out of the way.
    monkeypatch.setattr(policy, "MAX_BREAKER_DAILY_LOSS", 1.0)
    monkeypatch.setattr(policy, "MAX_DRAWDOWN", 1.0)


@pytest.fixture
def clock() -> Clock:
    return Clock(_tuesday())


@pytest.fixture
def feed() -> PriceFeed:
    return PriceFeed(SYMBOLS, seed=11)


@pytest.fixture
def system(make_system, clock: Clock) -> Checked:  # type: ignore[no-untyped-def]
    return make_system(StackConfig(symbols=SYMBOLS, limits=_wide(),  # type: ignore[no-any-return]
                                   engine_clock=clock))


def _open(s: Stack, feed: PriceFeed, symbols: list[str]) -> None:
    """Open longs with stops far away, so a fall is an open loss, not an exit."""
    for sym in symbols:
        s.generators[sym].push(LONG, stop_pct=0.6, reward_risk=5.0)
    s.cycle(feed)
    held = {p.symbol for p in s.broker.get_positions()}
    assert set(symbols) <= held, f"setup: expected {symbols} open, have {held}"


def _loss_pct(s: Stack, start_equity: float) -> float:
    return (start_equity - s.broker.get_account().equity) / start_equity


def _try_entry(s: Stack, feed: PriceFeed, sym: str) -> bool:
    """Push one long on ``sym``; True if a position was opened."""
    s.generators[sym].push(LONG, stop_pct=0.6, reward_risk=5.0)
    s.cycle(feed)
    return any(p.symbol == sym for p in s.broker.get_positions())


def _fall(s: Stack, feed: PriceFeed, symbols: list[str], pct: float) -> None:
    s.cycle(feed, moves={sym: -pct for sym in symbols})


def test_intraday_loss_over_2pct_blocks_new_entries(system: Checked, feed: PriceFeed) -> None:
    s = system.stack
    start = s.broker.get_account().equity
    # First check of the day happens here, while P&L is flat.
    _open(s, feed, SYMBOLS[:3])
    # Later the same day the open positions fall: about -2.5% of equity.
    _fall(s, feed, SYMBOLS[:3], 0.17)
    assert 0.02 < _loss_pct(s, start) < 0.04, _loss_pct(s, start)
    assert not s.engine.is_paused        # the breaker is not what stops it
    system.check()

    assert not _try_entry(s, feed, "GOOG"), "a new entry went out after a 2%+ loss today"
    system.check()


def test_restart_does_not_forget_todays_loss(system: Checked, feed: PriceFeed) -> None:
    s = system.stack
    _open(s, feed, SYMBOLS[:3])
    _fall(s, feed, SYMBOLS[:3], 0.17)
    s = system.restart()
    assert not _try_entry(s, feed, "GOOG"), "a restart cleared the daily loss limit"
    system.check()


def test_daily_loss_limit_resets_the_next_day(system: Checked, feed: PriceFeed,
                                              clock: Clock) -> None:
    s = system.stack
    start = s.broker.get_account().equity
    _open(s, feed, SYMBOLS[:3])
    _fall(s, feed, SYMBOLS[:3], 0.17)
    assert not _try_entry(s, feed, "GOOG")

    # Next day (same week, weekly loss ~2.5% < 5%): trading is allowed again,
    # even across a restart.
    clock.advance(days=1)
    s = system.restart()
    assert _loss_pct(s, start) < 0.05
    assert _try_entry(s, feed, "GOOG"), "still blocked the day after a bad day"
    system.check()


def test_weekly_loss_limit_blocks_then_resets_next_week(system: Checked, feed: PriceFeed,
                                                        clock: Clock) -> None:
    s = system.stack
    start = s.broker.get_account().equity
    _open(s, feed, SYMBOLS[:3])
    # Lose about 1.5% a day (under the 2% daily limit) for four days.
    for _ in range(4):
        _fall(s, feed, SYMBOLS[:3], 0.10)
        clock.advance(days=1)
        s.cycle(feed)
    loss = _loss_pct(s, start)
    assert 0.05 < loss < 0.09, loss
    system.check()
    assert not _try_entry(s, feed, "GOOG"), f"entry allowed after a {loss:.1%} weekly loss"

    # The next week starts fresh.
    clock.advance(days=7)
    s.cycle(feed)
    assert _try_entry(s, feed, "GOOG"), "still blocked the week after a bad week"
    system.check()


def test_a_withdrawal_is_not_a_trading_loss(make_system, feed: PriceFeed,  # type: ignore[no-untyped-def]
                                             clock: Clock) -> None:
    """Moving money out must not look like a 2% daily loss."""
    system = make_system(StackConfig(
        symbols=SYMBOLS, limits=_wide(), engine_clock=clock,
        funding_limits=FundingLimits(cooling_off_hours=0.0, max_withdrawal_cents=1_000_000,
                                     max_daily_withdrawal_cents=1_000_000)))
    s = system.stack
    s.cycle(feed)
    assert s.transfer("withdrawal", 5_000)["status"] == "settled"   # 5% of equity
    s.cycle(feed)
    system.check()
    assert _try_entry(s, feed, "AAPL"), "a withdrawal blocked trading as if it were a loss"
    system.check()
