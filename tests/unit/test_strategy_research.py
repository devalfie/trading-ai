"""Strategy adapter, TSMOM strategy, walk-forward optimisation."""

from __future__ import annotations

import pytest

from tests.conftest import make_ohlcv, make_trending_ohlcv
from trading_ai.backtesting.backtester import BacktestConfig, Backtester
from trading_ai.backtesting.optimize import walk_forward_optimize
from trading_ai.core.models import SignalDirection, TimeFrame
from trading_ai.engine.signal_generator import GeneratorConfig, SignalGenerator
from trading_ai.strategies.adapter import StrategySignalAdapter
from trading_ai.strategies.base import StrategyContext
from trading_ai.strategies.baselines import MACrossParams, MACrossStrategy
from trading_ai.strategies.composite import CompositeSignalStrategy
from trading_ai.strategies.registry import StrategySpec, default_registry
from trading_ai.strategies.tsmom import TSMOMParams, TSMOMStrategy


def _ctx(df):
    return StrategyContext(symbol="X", bars={TimeFrame.D1: df}, primary=TimeFrame.D1,
                           now=df.index[-1].to_pydatetime())


def test_tsmom_direction_and_warmup():
    up, down = make_trending_ohlcv(400, "up"), make_trending_ohlcv(400, "down")
    s = TSMOMStrategy()
    assert s.on_bars(_ctx(up))[0].direction == SignalDirection.LONG
    assert s.on_bars(_ctx(down)) == []                         # long-only default
    short = TSMOMStrategy(TSMOMParams(allow_short=True))
    assert short.on_bars(_ctx(down))[0].direction == SignalDirection.SHORT
    assert s.on_bars(_ctx(up.tail(100))) == []
    it = s.on_bars(_ctx(up))[0]
    assert it.stop < float(up["close"].iloc[-1])
    with pytest.raises(ValueError):
        TSMOMParams(skip=300)


def test_registry_builds_tsmom_from_yaml_style_spec():
    reg = default_registry()
    assert "tsmom" in reg.kinds
    s = reg.build(StrategySpec(id="t", kind="tsmom", params={"lookback": 126, "skip": 5}), "SPY")
    assert s.params["lookback"] == 126


def test_adapter_produces_signal_with_strategy_id_and_exits():
    up = make_trending_ohlcv(400, "up")
    sig = StrategySignalAdapter(TSMOMStrategy(), "X").generate(up)
    assert sig is not None and sig.direction == SignalDirection.LONG
    assert sig.metadata["strategy_id"] == "tsmom"
    assert sig.stop_loss is not None and sig.entry_price == pytest.approx(float(up["close"].iloc[-1]))
    assert StrategySignalAdapter(TSMOMStrategy(), "X").generate(up.tail(50)) is None


def test_adapter_passes_composite_signal_through():
    gen = SignalGenerator("X", config=GeneratorConfig(min_composite_score=0.01))
    adapter = StrategySignalAdapter(CompositeSignalStrategy(gen), "X")
    sig = adapter.generate(make_trending_ohlcv(300, "up"))
    assert sig is None or sig.components                      # the original Signal, untouched


def test_any_strategy_runs_through_backtester():
    df = make_trending_ohlcv(500, "up")
    for strat in (TSMOMStrategy(TSMOMParams(lookback=126, skip=5)),
                  MACrossStrategy(MACrossParams(fast=10, slow=30))):
        rep = Backtester(StrategySignalAdapter(strat, "X"),
                         BacktestConfig(sizing_mode="vol_target", warmup_bars=130)).run(df)
        assert rep.metrics.total_trades >= 1
        assert rep.equity_curve.iloc[-1] > 0


def test_walk_forward_optimize_reports_only_oos():
    df = make_ohlcv(900, seed=11)
    grid = [{"fast": 10, "slow": 30}, {"fast": 20, "slow": 50}]
    res = walk_forward_optimize(
        df, "X", lambda p: StrategySignalAdapter(MACrossStrategy(MACrossParams(**p)), "X"),
        grid, BacktestConfig(warmup_bars=60), n_folds=2, min_train_bars=400)
    assert len(res.folds) == 2
    assert all(p in grid for p in res.folds["params"])
    # OOS returns start at the first test bar, never inside the first training window
    assert res.oos_returns.index.min() >= df.index[400]
    assert res.summary["n_trials"] == 2
    assert 0.0 <= res.summary["psr"] <= 1.0
    assert 0.5 <= res.param_stability <= 1.0


def test_walk_forward_optimize_validates_inputs():
    df = make_ohlcv(300)
    with pytest.raises(ValueError):
        walk_forward_optimize(df, "X", lambda p: None, [], n_folds=2)
    with pytest.raises(ValueError):
        walk_forward_optimize(df, "X", lambda p: None, [{}], n_folds=4, min_train_bars=290)
