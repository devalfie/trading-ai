"""A rounding-size difference must not change what a limit or a stop does.

Equity and prices are floats: a loss of exactly the limit can compute as
0.019999999999999997, and a stop of 98.0 as 97.99999999999999. Both have to
act (stop trading, sell), whichever way the last bit fell.
"""

from __future__ import annotations

import pandas as pd
import pytest

from trading_ai.engine.exits import ExitLevels, ExitManager
from trading_ai.risk import policy
from trading_ai.risk.limits import CircuitBreaker, TradingLimits
from trading_ai.sim.runner import touched_price

NUDGE = 1e-13


def _short_of(limit: float) -> tuple[float, float]:
    """A (start, now) in whole cents, down exactly ``limit``, that computes below it."""
    for dollars in range(10_000, 200_000):
        start, now = float(dollars), round(dollars * (1 - limit) * 100) / 100
        if (start - now) / start < limit:
            return start, now
    raise AssertionError("no such pair")


@pytest.mark.parametrize("limit", [0.02, 0.05])
def test_breaker_trips_on_a_loss_of_exactly_the_limit(limit):
    start, now = _short_of(limit)
    breaker = CircuitBreaker(TradingLimits(daily_loss_limit_pct=limit, max_drawdown_pct=0.5))
    breaker.update(start)
    assert breaker.update(now) is not None


def test_a_loss_clearly_under_the_limit_does_not_trip():
    breaker = CircuitBreaker(TradingLimits(daily_loss_limit_pct=0.02, max_drawdown_pct=0.5))
    breaker.update(100_000.0)
    assert breaker.update(98_000.01) is None
    assert not policy.reached(0.0199999, 0.02)


@pytest.mark.parametrize("side, stop, price", [("buy", 98.0, 98.0), ("sell", 102.0, 102.0)])
@pytest.mark.parametrize("nudge", [-NUDGE, 0.0, NUDGE])
def test_a_price_at_the_stop_sells_whichever_way_it_rounds(side, stop, price, nudge):
    levels = ExitLevels(side=side, stop_loss=stop)
    moved = price * (1 + nudge)
    assert ExitManager._crossed(levels, moved) is not None
    bar = pd.Series({"open": 100.0, "high": moved if side == "sell" else 100.0,
                     "low": moved if side == "buy" else 100.0, "close": 100.0})
    assert touched_price(levels, bar) == stop


def test_a_price_a_cent_from_the_stop_does_not_sell():
    levels = ExitLevels(side="buy", stop_loss=98.0)
    assert ExitManager._crossed(levels, 98.01) is None
