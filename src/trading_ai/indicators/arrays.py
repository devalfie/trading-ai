"""
Array versions of the pandas operations the indicators use most.

A replay computes every indicator on every bar, and on a few hundred rows
pandas spends far longer building and aligning Series than doing the sums.
These work on plain arrays and give bit-identical results: element-wise maths
is the same IEEE arithmetic, and rolling and exponential windows still run
through pandas.
"""

from __future__ import annotations

import numpy as np
import pandas as pd


def values(df: pd.DataFrame, column: str) -> np.ndarray:
    return df[column].to_numpy(dtype=float)


def shift(a: np.ndarray, n: int = 1) -> np.ndarray:
    """``Series.shift(n)`` for n >= 1."""
    out = np.full(len(a), np.nan)
    out[n:] = a[:-n]
    return out


def clip(a: np.ndarray, lower: float | None = None, upper: float | None = None) -> np.ndarray:
    """``Series.clip``: NaN (and the sign of zero) pass through."""
    if lower is not None:
        a = np.where(a < lower, lower, a)
    if upper is not None:
        a = np.where(a > upper, upper, a)
    return a


def true_range(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    previous = shift(close)
    # fmax skips NaN, like DataFrame.max(axis=1): the first bar is high - low.
    return np.fmax(np.fmax(high - low, np.abs(high - previous)), np.abs(low - previous))


def ewm_mean(a: np.ndarray, *, alpha: float | None = None, span: float | None = None) -> np.ndarray:
    return pd.Series(a, copy=False).ewm(alpha=alpha, span=span, adjust=False).mean().to_numpy()


def rolling_mean(a: np.ndarray, window: int) -> np.ndarray:
    return pd.Series(a, copy=False).rolling(window).mean().to_numpy()


def rolling_std(a: np.ndarray, window: int) -> np.ndarray:
    return pd.Series(a, copy=False).rolling(window).std().to_numpy()


def rolling_sum(a: np.ndarray, window: int) -> np.ndarray:
    return pd.Series(a, copy=False).rolling(window).sum().to_numpy()


def rolling_max(a: np.ndarray, window: int) -> np.ndarray:
    return pd.Series(a, copy=False).rolling(window).max().to_numpy()


def rolling_min(a: np.ndarray, window: int) -> np.ndarray:
    return pd.Series(a, copy=False).rolling(window).min().to_numpy()
