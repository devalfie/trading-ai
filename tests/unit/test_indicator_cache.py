"""Per-call indicator memo and the vectorised CCI are exact."""

from __future__ import annotations

import numpy as np
import pandas as pd

from tests.conftest import make_ohlcv
from trading_ai.indicators.cache import indicator_cache, memoize
from trading_ai.indicators.momentum import cci
from trading_ai.indicators.trend import adx


def test_memo_only_inside_the_block_and_returns_copies():
    calls = []

    @memoize
    def f(df, n=1):
        calls.append(n)
        return df["close"] * n

    df = make_ohlcv(30)
    f(df), f(df)
    assert len(calls) == 2                       # no cache outside a block
    with indicator_cache():
        a = f(df, 2)
        b = f(df, 2)
        f(df.copy(), 2)                          # different object: recomputed
        a.iloc[0] = -1.0                         # callers can't corrupt the cache
        assert f(df, 2).iloc[0] != -1.0
    assert len(calls) == 2 + 2
    assert b.equals(df["close"] * 2)


def test_adx_cached_equals_uncached():
    df = make_ohlcv(300, seed=4)
    plain = adx(df, 14)
    with indicator_cache():
        adx(df, 14)
        cached = adx(df, 14)
    pd.testing.assert_frame_equal(plain, cached)


def test_vectorised_cci_is_bit_identical_to_rolling_apply():
    for seed in range(10):
        df = make_ohlcv(300, seed=seed)
        tp = (df["high"] + df["low"] + df["close"]) / 3
        mad = tp.rolling(20).apply(lambda x: np.abs(x - x.mean()).mean(), raw=True)
        expected = (tp - tp.rolling(20).mean()) / (0.015 * mad)
        got = cci(df, 20)
        assert np.array_equal(got.to_numpy(), expected.to_numpy(), equal_nan=True)
