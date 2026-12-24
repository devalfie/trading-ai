"""The array helpers the indicators use must give exactly what pandas gives."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from trading_ai.indicators import arrays as ar


def _series(seed: int) -> pd.Series:
    rng = np.random.default_rng(seed)
    values = np.round(rng.normal(0, 3, 300))     # plenty of ties and zeros
    values[rng.integers(0, 300, 20)] = np.nan
    values[:3] = [np.nan, -0.0, 0.0]
    return pd.Series(values)


def _exact(got: np.ndarray, want: pd.Series) -> None:
    np.testing.assert_array_equal(got, want.to_numpy(dtype=float))
    np.testing.assert_array_equal(np.signbit(np.nan_to_num(got)),
                                  np.signbit(np.nan_to_num(want.to_numpy(dtype=float))))


@pytest.mark.parametrize("seed", range(5))
def test_shift_and_clip_match_pandas(seed: int) -> None:
    s = _series(seed)
    a = s.to_numpy()
    _exact(ar.shift(a), s.shift())
    _exact(ar.shift(a, 10), s.shift(10))
    _exact(ar.clip(a, lower=0), s.clip(lower=0))
    _exact(ar.clip(a, -2, 2), s.clip(-2, 2))


@pytest.mark.parametrize("seed", range(5))
def test_true_range_matches_pandas(seed: int) -> None:
    close = _series(seed)
    high, low = close + _series(seed + 10).abs(), close - _series(seed + 20).abs()
    want = pd.concat([high - low, (high - close.shift()).abs(), (low - close.shift()).abs()],
                     axis=1).max(axis=1)
    _exact(ar.true_range(high.to_numpy(), low.to_numpy(), close.to_numpy()), want)


@pytest.mark.parametrize("seed", range(5))
def test_windows_match_pandas(seed: int) -> None:
    s = _series(seed)
    a = s.to_numpy()
    _exact(ar.ewm_mean(a, alpha=1 / 14), s.ewm(alpha=1 / 14, adjust=False).mean())
    _exact(ar.ewm_mean(a, span=20), s.ewm(span=20, adjust=False).mean())
    for mine, name in ((ar.rolling_mean, "mean"), (ar.rolling_std, "std"), (ar.rolling_sum, "sum"),
                       (ar.rolling_max, "max"), (ar.rolling_min, "min")):
        _exact(mine(a, 20), getattr(s.rolling(20), name)())
