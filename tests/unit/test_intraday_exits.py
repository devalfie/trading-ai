"""Stops and targets touched during a day: what the replay does, and the live switch."""

from __future__ import annotations

import pandas as pd
import pytest

from trading_ai.engine.exits import ExitConfig, ExitLevels
from trading_ai.sim.runner import touched_price


def _bar(open_: float, low: float, high: float) -> pd.Series:
    return pd.Series({"open": open_, "high": high, "low": low, "close": open_})


@pytest.mark.parametrize(("bar", "price"), [
    (_bar(100, 96, 104), None),      # neither level reached
    (_bar(100, 94, 104), 95.0),      # stop touched: sold at the stop
    (_bar(90, 88, 91), 90),          # gapped through the stop: sold at the open
    (_bar(100, 96, 111), 110.0),     # target touched
    (_bar(115, 112, 116), 115),      # gapped over the target
    (_bar(100, 90, 120), 95.0),      # both in one day: count the stop
])
def test_long_position(bar, price):
    levels = ExitLevels(side="buy", stop_loss=95.0, take_profit=110.0)
    assert touched_price(levels, bar) == price


def test_short_position_mirrors_the_long_one():
    levels = ExitLevels(side="sell", stop_loss=105.0, take_profit=90.0)
    assert touched_price(levels, _bar(100, 96, 106)) == 105.0
    assert touched_price(levels, _bar(100, 89, 101)) == 90.0


def test_targets_can_be_left_to_the_close():
    levels = ExitLevels(side="buy", stop_loss=95.0, take_profit=110.0)
    assert touched_price(levels, _bar(115, 112, 116), intraday_targets=False) is None
    assert touched_price(levels, _bar(100, 94, 120), intraday_targets=False) == 95.0


def test_intraday_targets_setting():
    assert ExitConfig.from_env({}).intraday_targets is False
    assert ExitConfig.from_env({"TRADING_EXIT_INTRADAY_TARGETS": "1"}).intraday_targets is True
