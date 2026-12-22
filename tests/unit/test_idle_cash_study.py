"""Idle-cash study: close-only bars, fund prices, and the cached-signal replay."""

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).parents[2] / "scripts"))

from idle_cash_study import (  # noqa: E402
    Variant,
    bars_from_closes,
    compute_signals,
    fund_index,
    replay,
)

from trading_ai.core.models import RiskParameters, TimeFrame  # noqa: E402
from trading_ai.engine.decision_engine import EngineConfig  # noqa: E402


def _index(n: int) -> pd.DatetimeIndex:
    return pd.date_range("2005-01-03", periods=n, freq="B", tz="UTC", name="timestamp")


def _closes(n: int = 140) -> pd.Series:
    rng = np.random.default_rng(3)
    return pd.Series(100 * np.exp(np.cumsum(0.004 + 0.008 * rng.standard_normal(n))),
                     index=_index(n))


def test_close_only_bars_are_valid_and_use_no_future_closes():
    close = _closes()
    bars = bars_from_closes(close)
    assert (bars.high >= bars[["open", "close"]].max(axis=1)).all()
    assert (bars.low <= bars[["open", "close"]].min(axis=1)).all()
    pd.testing.assert_frame_equal(bars.iloc[:60], bars_from_closes(close.iloc[:60]),
                                  check_freq=False)


def test_fund_index_earns_yesterdays_yield_after_the_fee():
    idx = pd.date_range("2005-01-03", periods=366, freq="D", tz="UTC")
    fund = fund_index(pd.Series(0.05, index=idx), fee=0.01)
    assert fund.iloc[-1] / fund.iloc[0] == pytest.approx((1 + 0.04 / 365) ** 365)
    late = fund_index(pd.Series([0.0] * 10 + [0.05] * 356, index=idx), fee=0.0)
    assert late.iloc[10] == late.iloc[0] and late.iloc[11] > late.iloc[10]


def test_replay_matches_across_runs_and_reports_the_confidence_floor():
    bars = bars_from_closes(_closes())
    signals = {"AAA": compute_signals("AAA", bars, warmup=60)}
    tape = {"AAA": bars.iloc[60:]}
    cfg = EngineConfig(primary_timeframe=TimeFrame.D1)
    strict = replay(tape, signals, Variant("no signal is ever sure enough", engine=cfg,
                                           risk=RiskParameters(min_confidence=1.01)))
    assert strict["stats"]["orders"] == 0 and strict["invested"].max() == 0
    assert strict["reasons"]["confidence floor"] > 0
    loose = Variant("no floor", engine=cfg, risk=RiskParameters(min_confidence=0.0))
    a, b = replay(tape, signals, loose), replay(tape, signals, loose)
    assert a["stats"]["orders"] > 0 and 0 < a["invested"].max() < 0.10
    pd.testing.assert_series_equal(a["equity"], b["equity"])
    fund = fund_index(pd.Series(0.05, index=tape["AAA"].index))
    swept = replay(tape, signals, loose, fund=fund)
    assert swept["equity"].iloc[-1] > a["equity"].iloc[-1]
    assert swept["stats"]["orders"] == a["stats"]["orders"]
