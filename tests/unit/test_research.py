"""Research statistics, vol-target sizing, TSMOM and trend filter."""

from __future__ import annotations

from datetime import datetime

import numpy as np
import pandas as pd
import pytest

from tests.conftest import make_trending_ohlcv
from trading_ai.backtesting.backtester import BacktestConfig, Backtester
from trading_ai.backtesting.research import (
    bootstrap_sharpe_ci,
    deflated_sharpe_ratio,
    expected_max_sharpe,
    probabilistic_sharpe_ratio,
    run_research,
    sharpe_ratio,
)
from trading_ai.data import SyntheticProvider
from trading_ai.engine.signal_generator import GeneratorConfig, SignalGenerator


def _returns(mu: float, sd: float = 0.01, n: int = 1000, seed: int = 1) -> np.ndarray:
    return np.random.default_rng(seed).normal(mu, sd, n)


class TestSharpeStats:
    def test_sharpe_sign(self):
        assert sharpe_ratio(_returns(0.001)) > 0 > sharpe_ratio(_returns(-0.001))

    def test_psr_high_for_real_edge_and_half_for_none(self):
        assert probabilistic_sharpe_ratio(_returns(0.002)) > 0.99
        assert probabilistic_sharpe_ratio(_returns(-0.002)) < 0.01
        # Under no edge, PSR is ~uniform: its average over many samples is ~0.5
        avg = np.mean([probabilistic_sharpe_ratio(_returns(0.0, seed=k)) for k in range(200)])
        assert 0.4 < avg < 0.6

    def test_more_trials_deflate_more(self):
        r = _returns(0.0008)
        assert deflated_sharpe_ratio(r, 100) < deflated_sharpe_ratio(r, 2) <= \
            probabilistic_sharpe_ratio(r) + 1e-12

    def test_expected_max_sharpe_grows_with_trials(self):
        assert expected_max_sharpe(1, 0.1) == 0
        assert expected_max_sharpe(10, 0.1) < expected_max_sharpe(1000, 0.1)

    def test_bootstrap_ci_contains_point_estimate(self):
        r = _returns(0.001)
        lo, hi = bootstrap_sharpe_ci(r)
        assert lo < sharpe_ratio(r) < hi

    def test_bootstrap_short_series_is_nan(self):
        lo, hi = bootstrap_sharpe_ci(_returns(0.001, n=10))
        assert np.isnan(lo) and np.isnan(hi)


def test_vol_target_sizes_inverse_to_volatility():
    bt = Backtester(SignalGenerator("X"), BacktestConfig(sizing_mode="vol_target", target_vol=0.15,
                                                          max_gross_leverage=5.0))
    idx = pd.date_range("2024-01-01", periods=60, freq="B", tz="UTC")
    rng = np.random.default_rng(0)
    calm = pd.DataFrame({"close": 100 * np.exp(np.cumsum(rng.normal(0, 0.005, 60)))}, index=idx)
    wild = pd.DataFrame({"close": 100 * np.exp(np.cumsum(rng.normal(0, 0.03, 60)))}, index=idx)
    q_calm = bt._vol_target_quantity(100_000, 100, calm, 1.0)
    q_wild = bt._vol_target_quantity(100_000, 100, wild, 1.0)
    assert q_calm > 3 * q_wild
    # leverage cap
    capped = Backtester(SignalGenerator("X"), BacktestConfig(sizing_mode="vol_target",
                                                             max_gross_leverage=1.0))
    assert capped._vol_target_quantity(100_000, 100, calm, 1.0) * 100 <= 100_000 + 1e-6


def test_tsmom_component_sign_follows_trend():
    up, down = make_trending_ohlcv(400, "up"), make_trending_ohlcv(400, "down")
    gen = SignalGenerator("X")
    assert gen._tsmom_series(up).iloc[-1] > 0.5
    assert gen._tsmom_series(down).iloc[-1] < -0.5
    assert pd.isna(gen._tsmom_series(up.tail(100)).iloc[-1])


def test_trend_filter_blocks_counter_trend_signals():
    down = make_trending_ohlcv(400, "down")
    gen = SignalGenerator("X", config=GeneratorConfig(min_composite_score=0.01, trend_filter=True,
                                                      enable_adaptive_weights=False))
    sig = gen.generate(down)
    assert sig is None or sig.direction.value == "short"


def test_run_research_end_to_end():
    res = run_research(
        ["AAA", "BBB"], SyntheticProvider(), start=datetime(2016, 1, 1), end=datetime(2022, 1, 1),
        config=BacktestConfig(sizing_mode="vol_target"), n_periods=2, n_trials=3,
    )
    assert set(res.windows["symbol"]) == {"AAA", "BBB"}
    assert len(res.windows) == 4
    for key in ("sharpe", "psr", "deflated_sharpe", "pct_windows_beating_hold"):
        assert key in res.summary
    assert 0.0 <= res.summary["psr"] <= 1.0
    assert isinstance(res.verdict(), str) and res.verdict()


def test_run_research_skips_bad_symbols():
    class Broken:
        def get_bars(self, *a, **k):
            raise RuntimeError("boom")
    res = run_research(["X"], Broken(), start=datetime(2020, 1, 1))
    assert res.windows.empty
    assert "No out-of-sample" in res.verdict()


@pytest.mark.parametrize("mode", ["risk", "vol_target"])
def test_backtest_runs_in_both_sizing_modes(mode):
    df = make_trending_ohlcv(450, "up")
    rep = Backtester(SignalGenerator("X", config=GeneratorConfig(min_composite_score=0.05)),
                     BacktestConfig(sizing_mode=mode)).run(df)
    assert rep.equity_curve.iloc[-1] > 0
