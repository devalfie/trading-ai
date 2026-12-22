"""Trend study harness: the cache must not change results, and the scoring must be right."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import trend_study as ts  # noqa: E402  (importing it patches nothing)


def _closes(n: int = 420, seed: int = 3) -> pd.Series:
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2000-01-03", periods=n, freq="B", tz="UTC")
    return pd.Series(50 * np.exp(np.cumsum(rng.normal(6e-4, 0.015, n))), index=idx)


def test_bars_from_closes_use_no_future_prices():
    c = _closes()
    full, cut = ts.bars_from_closes(c, 0.35), ts.bars_from_closes(c.iloc[:300], 0.35)
    pd.testing.assert_frame_equal(full.iloc[10:299], cut.iloc[10:299], check_freq=False)
    assert (full.high >= full[["open", "close"]].max(axis=1)).all()
    assert (full.low <= full[["open", "close"]].min(axis=1)).all()


def test_alpha_beta_recovers_a_scaled_market():
    x = np.random.default_rng(0).normal(5e-4, 0.01, 4000)
    alpha, _, beta = ts.alpha_beta(0.3 * x + 1e-4, x)
    assert abs(beta - 0.3) < 1e-9 and abs(alpha - 0.0252) < 1e-9


def test_bootstrap_sees_a_clear_winner_and_a_tie():
    r = np.random.default_rng(1).normal(0, 0.01, 1500)
    assert ts.bootstrap_diff(r + 2e-3, r, n=200)[2] == 1.0
    assert ts.bootstrap_diff(r, r, n=50)[:2] == (0.0, 0.0)


CACHE_CHECK = """
import sys; sys.path[:0] = [{scripts!r}, {tests!r}]
import trend_study as ts
from test_trend_study import _closes
from loguru import logger; logger.remove()
df = ts.bars_from_closes(_closes(), 0.35)
def signals():
    g = ts.make_generator(ts.CONTENDERS["composite"], "X")
    out = [g.generate(df.iloc[e - 300:e]) for e in range(380, 419)]
    return [s and (s.direction, s.confidence, s.stop_loss, s.take_profit, s.regime) for s in out]
plain = signals(); ts.install_cache(); first = signals(); n = len(ts.MEMO); again = signals()
assert plain == first == again and any(plain) and len(ts.MEMO) == n
"""


def test_cached_indicators_give_identical_signals():
    # In a subprocess, because install_cache patches the engine for the whole process.
    code = CACHE_CHECK.format(scripts=str(ROOT / "scripts"), tests=str(Path(__file__).parent))
    subprocess.run([sys.executable, "-c", code], check=True, timeout=120)
