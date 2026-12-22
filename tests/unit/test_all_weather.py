"""The all-weather trend rule (strategies/all_weather.py)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from trading_ai.core.models import SignalDirection, TimeFrame
from trading_ai.research.arena.candidates import load_candidate
from trading_ai.research.arena.engine import CAPITAL, engine_factory
from trading_ai.sim.runner import SimRunner
from trading_ai.strategies import StrategyContext, default_registry
from trading_ai.strategies.all_weather import AllWeatherParams, AllWeatherStrategy

REPO = Path(__file__).resolve().parents[2]
CANDIDATE = REPO / "config" / "candidates" / "all_weather.yaml"


def _df(close: np.ndarray) -> pd.DataFrame:
    index = pd.bdate_range("2019-01-01", periods=len(close), tz="UTC")
    return pd.DataFrame({"open": close, "high": close + 0.5, "low": close - 0.5,
                         "close": close, "volume": 5_000_000.0}, index=index)


def _intents(strategy: AllWeatherStrategy, close: np.ndarray) -> list:
    df = _df(close)
    ctx = StrategyContext(symbol="SPY", bars={TimeFrame.D1: df}, primary=TimeFrame.D1,
                          now=datetime.now(UTC))
    return strategy.on_bars(ctx)


UP = np.linspace(80, 120, 260)
DOWN = UP[::-1]


@pytest.mark.parametrize("rule", ["sma", "momentum"])
def test_long_in_an_uptrend_close_in_a_downtrend(rule):
    s = AllWeatherStrategy(AllWeatherParams(rule=rule))
    [up] = _intents(s, UP)
    assert up.direction is SignalDirection.LONG
    assert up.stop < UP[-1] < up.target
    # The target is far enough that the risk manager's 1.5R default never caps a trend.
    assert up.target - UP[-1] > 10 * (UP[-1] - up.stop)
    [down] = _intents(s, DOWN)
    assert down.direction is SignalDirection.CLOSE


def test_exit_band_holds_without_buying():
    close = np.r_[np.full(259, 100.0), 99.0]          # 1% under a flat average
    assert _intents(AllWeatherStrategy(AllWeatherParams(exit_band=0.02)), close) == []
    [intent] = _intents(AllWeatherStrategy(), close)
    assert intent.direction is SignalDirection.CLOSE


def test_silent_until_warmed_up():
    s = AllWeatherStrategy()
    assert _intents(s, UP[: s.warmup_bars - 1]) == []


@pytest.mark.parametrize("bad", [
    {"rule": "nope"}, {"period": 1}, {"skip": 200}, {"exit_band": 1.0},
    {"stop_atr": 0}, {"target_atr": 5.0}, {"conviction": 0},
])
def test_params_are_checked(bad):
    with pytest.raises(ValueError):
        AllWeatherParams(**bad)


def test_candidate_file_loads_through_the_registry():
    candidate = load_candidate(str(CANDIDATE))
    reg = default_registry()
    [spec] = reg.parse({"strategies": candidate.resolved_strategies()})
    assert spec.kind == "all_weather"
    assert {"SPY", "IEF", "GLD", "DBC"} <= set(spec.symbols or ())


def test_engine_buys_the_uptrend_and_sells_when_it_turns():
    close = np.r_[np.linspace(80, 120, 320), np.linspace(120, 80, 160)]
    strategies = load_candidate(str(CANDIDATE)).resolved_strategies()
    runner = SimRunner(engine_factory(["SPY"], strategies), timeframe=TimeFrame.D1,
                       initial_capital=CAPITAL, warmup_bars=210, max_history=320)
    result = runner.run({"SPY": _df(close)})
    assert not result.errors
    sides = [str(o.side).lower().rsplit(".", 1)[-1] for o in result.orders]
    assert sides[:2] == ["buy", "sell"]
    assert sides.count("sell") >= 1 and sides[-1] == "sell"      # flat at the end
