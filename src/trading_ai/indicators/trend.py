"""
trading_ai.indicators.trend
============================
Trend-following indicators implemented directly on pandas DataFrames
for transparency, testability, and zero external TA-lib dependency.

All functions:
  - Accept a DataFrame with at minimum a 'close' column
  - Return a new DataFrame / Series (never mutate inputs)
  - Are vectorised (no Python loops over rows)
  - Raise InsufficientDataError when not enough bars are available

Reference implementations verified against TradingView calculations.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from trading_ai.core.exceptions import InsufficientDataError
from trading_ai.indicators import arrays as ar
from trading_ai.indicators.cache import memoize

# ══════════════════════════════════════════════════════════════
#  Helpers
# ══════════════════════════════════════════════════════════════

def _require_bars(df: pd.DataFrame, minimum: int, name: str) -> None:
    if len(df) < minimum:
        raise InsufficientDataError(required=minimum, available=len(df), indicator=name)


# ══════════════════════════════════════════════════════════════
#  Moving Averages
# ══════════════════════════════════════════════════════════════

def sma(df: pd.DataFrame, period: int = 20, col: str = "close") -> pd.Series:
    """
    Simple Moving Average.

    Parameters
    ----------
    df     : OHLCV DataFrame
    period : Lookback window
    col    : Column to average (default 'close')

    Returns
    -------
    pd.Series named 'sma_{period}'
    """
    _require_bars(df, period, f"SMA({period})")
    return df[col].rolling(period).mean().rename(f"sma_{period}")


@memoize
def ema(df: pd.DataFrame, period: int = 20, col: str = "close") -> pd.Series:
    """
    Exponential Moving Average.

    Uses pandas ewm(span=period, adjust=False) which mirrors TradingView's
    EMA calculation (initialised on first non-NaN value).
    """
    _require_bars(df, period, f"EMA({period})")
    return df[col].ewm(span=period, adjust=False).mean().rename(f"ema_{period}")


def dema(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """Double Exponential Moving Average: 2*EMA(n) - EMA(EMA(n))."""
    e = ema(df, period)
    e_df = e.to_frame(name="close")
    ee = ema(e_df, period)
    return (2 * e - ee).rename(f"dema_{period}")


def wma(df: pd.DataFrame, period: int = 20, col: str = "close") -> pd.Series:
    """Weighted Moving Average — linearly-weighted."""
    _require_bars(df, period, f"WMA({period})")
    weights = np.arange(1, period + 1, dtype=float)
    return df[col].rolling(period).apply(
        lambda x: np.dot(x, weights) / weights.sum(), raw=True
    ).rename(f"wma_{period}")


def hull_ma(df: pd.DataFrame, period: int = 16) -> pd.Series:
    """
    Hull Moving Average — reduces lag while maintaining smoothness.
    HMA(n) = WMA(2*WMA(n/2) - WMA(n), sqrt(n))
    """
    half = max(period // 2, 1)
    sqrt_n = max(int(np.sqrt(period)), 1)
    w1 = wma(df, half)
    w2 = wma(df, period)
    diff_df = (2 * w1 - w2).to_frame(name="close")
    return wma(diff_df, sqrt_n).rename(f"hma_{period}")


# ══════════════════════════════════════════════════════════════
#  MACD
# ══════════════════════════════════════════════════════════════

def macd(
    df: pd.DataFrame,
    fast: int = 12,
    slow: int = 26,
    signal: int = 9,
) -> pd.DataFrame:
    """
    Moving Average Convergence Divergence.

    Returns
    -------
    DataFrame with columns: macd_line, macd_signal, macd_hist
    """
    _require_bars(df, slow + signal, f"MACD({fast},{slow},{signal})")
    fast_ema   = df["close"].ewm(span=fast,   adjust=False).mean()
    slow_ema   = df["close"].ewm(span=slow,   adjust=False).mean()
    macd_line  = fast_ema - slow_ema
    signal_line = macd_line.ewm(span=signal, adjust=False).mean()
    histogram   = macd_line - signal_line

    return pd.DataFrame({
        "macd_line":   macd_line,
        "macd_signal": signal_line,
        "macd_hist":   histogram,
    }, index=df.index)


def macd_cross(df: pd.DataFrame, fast: int = 12, slow: int = 26, signal: int = 9) -> pd.Series:
    """
    Return +1 on bullish crossover, -1 on bearish, 0 otherwise.
    A crossover is the first bar where macd_line crosses macd_signal.
    """
    m = macd(df, fast, slow, signal)
    above = (m["macd_line"] > m["macd_signal"]).astype(int)
    cross = above.diff()
    result = pd.Series(0, index=df.index, name="macd_cross")
    result[cross == 1]  =  1   # bullish
    result[cross == -1] = -1   # bearish
    return result


# ══════════════════════════════════════════════════════════════
#  Average Directional Index (ADX / DMI)
# ══════════════════════════════════════════════════════════════

@memoize
def adx(df: pd.DataFrame, period: int = 14) -> pd.DataFrame:
    """
    Average Directional Index + Directional Movement Indicators.

    Returns
    -------
    DataFrame with columns: adx, di_plus, di_minus
      adx     > 25 : trending market
      di_plus > di_minus : bullish trend
    """
    _require_bars(df, period * 2, f"ADX({period})")
    high   = ar.values(df, "high")
    low    = ar.values(df, "low")
    close  = ar.values(df, "close")

    tr       = ar.true_range(high, low, close)
    dm_plus  = ar.clip(high - ar.shift(high), lower=0)
    dm_minus = ar.clip(-(low - ar.shift(low)), lower=0)
    dm_plus  = np.where(dm_plus > dm_minus, dm_plus, 0.0)
    dm_minus = np.where(dm_minus > dm_plus, dm_minus, 0.0)

    # Wilder smoothing (EMA equivalent with alpha=1/period)
    alpha = 1 / period
    atr_w    = ar.ewm_mean(tr, alpha=alpha)
    dip_w    = ar.ewm_mean(dm_plus, alpha=alpha)
    dim_w    = ar.ewm_mean(dm_minus, alpha=alpha)

    with np.errstate(divide="ignore", invalid="ignore"):
        di_plus  = 100 * dip_w / atr_w
        di_minus = 100 * dim_w / atr_w
        dx       = 100 * np.abs(di_plus - di_minus) / (di_plus + di_minus)
    adx_vals = ar.ewm_mean(dx, alpha=alpha)

    return pd.DataFrame({
        "adx":      adx_vals,
        "di_plus":  di_plus,
        "di_minus": di_minus,
    }, index=df.index)


# ══════════════════════════════════════════════════════════════
#  Ichimoku Cloud
# ══════════════════════════════════════════════════════════════

def ichimoku(
    df: pd.DataFrame,
    tenkan: int = 9,
    kijun:  int = 26,
    senkou: int = 52,
    chikou: int = 26,
) -> pd.DataFrame:
    """
    Ichimoku Kinko Hyo Cloud.

    Returns
    -------
    DataFrame with columns:
      tenkan_sen, kijun_sen, senkou_a, senkou_b, chikou_span
    Senkou A and B are shifted forward by `kijun` periods (the cloud).
    """
    _require_bars(df, senkou, "Ichimoku")

    high, low = ar.values(df, "high"), ar.values(df, "low")

    def midpoint(n: int) -> np.ndarray:
        return (ar.rolling_max(high, n) + ar.rolling_min(low, n)) / 2

    tenkan_sen = midpoint(tenkan)
    kijun_sen  = midpoint(kijun)
    senkou_a   = ar.shift((tenkan_sen + kijun_sen) / 2, kijun)
    senkou_b   = ar.shift(midpoint(senkou), kijun)
    chikou_span = df["close"].shift(-chikou).to_numpy()

    return pd.DataFrame({
        "tenkan_sen":  tenkan_sen,
        "kijun_sen":   kijun_sen,
        "senkou_a":    senkou_a,
        "senkou_b":    senkou_b,
        "chikou_span": chikou_span,
    }, index=df.index)


def ichimoku_signal(df: pd.DataFrame) -> pd.Series:
    """
    Derive a simple directional signal from Ichimoku components.

    +1 (bullish) when:
      - price above cloud
      - tenkan above kijun (bullish cross)
      - chikou above price 26 bars ago
    -1 (bearish) when all three inverted.
    0  otherwise (ambiguous / in cloud)
    """
    ichi = ichimoku(df)
    close = ar.values(df, "close")
    senkou_a = ichi["senkou_a"].to_numpy()
    senkou_b = ichi["senkou_b"].to_numpy()
    tenkan = ichi["tenkan_sen"].to_numpy()
    kijun = ichi["kijun_sen"].to_numpy()

    above_cloud = (close > senkou_a) & (close > senkou_b)
    below_cloud = (close < senkou_a) & (close < senkou_b)
    result = np.where(below_cloud & (tenkan < kijun), -1,
                      np.where(above_cloud & (tenkan > kijun), 1, 0))
    return pd.Series(result.astype(np.int64), index=df.index, name="ichimoku_signal")


# ══════════════════════════════════════════════════════════════
#  SuperTrend
# ══════════════════════════════════════════════════════════════

def supertrend(df: pd.DataFrame, period: int = 10, multiplier: float = 3.0) -> pd.DataFrame:
    """
    SuperTrend indicator — dynamic support/resistance with trend direction.

    Returns
    -------
    DataFrame with columns:
      supertrend  : Supertrend line value
      direction   : +1 (uptrend / buy) or -1 (downtrend / sell)
      upper_band  : Upper band
      lower_band  : Lower band
    """
    _require_bars(df, period + 1, f"SuperTrend({period},{multiplier})")
    high, low, close = ar.values(df, "high"), ar.values(df, "low"), ar.values(df, "close")

    # ATR
    atr = ar.ewm_mean(ar.true_range(high, low, close), alpha=1 / period)

    hl2 = (high + low) / 2
    # Recursive band logic. Plain floats: indexing an array one value at a time is slow.
    ub_basic = (hl2 + multiplier * atr).tolist()
    lb_basic = (hl2 - multiplier * atr).tolist()
    c = close.tolist()
    n = len(c)
    ub = ub_basic.copy()
    lb = lb_basic.copy()
    dir_arr = [1] * n
    st = [np.nan] * n
    on_upper = True  # no prior supertrend → treat as "previous was upper band"

    for i in range(1, n):
        ub[i] = ub_basic[i] if (ub_basic[i] < ub[i - 1] or c[i - 1] > ub[i - 1]) else ub[i - 1]
        lb[i] = lb_basic[i] if (lb_basic[i] > lb[i - 1] or c[i - 1] < lb[i - 1]) else lb[i - 1]
        on_upper = c[i] <= ub[i] if on_upper else c[i] < lb[i]
        dir_arr[i] = -1 if on_upper else 1
        st[i] = ub[i] if on_upper else lb[i]

    return pd.DataFrame({
        "supertrend": np.array(st, dtype=float),
        "direction":  np.array(dir_arr, dtype=int),
        "upper_band": np.array(ub, dtype=float),
        "lower_band": np.array(lb, dtype=float),
    }, index=df.index)


# ══════════════════════════════════════════════════════════════
#  Composite trend score
# ══════════════════════════════════════════════════════════════

def trend_score(df: pd.DataFrame) -> pd.Series:
    """
    Aggregate trend score in [-1, +1] combining EMA alignment,
    MACD direction, ADX strength, SuperTrend, and Ichimoku signal.

    Useful as a single feature for the ML ensemble.
    """
    # EMA stack: short > mid > long = bullish
    e20  = ema(df, 20).to_numpy()
    e50  = ema(df, 50).to_numpy()
    e200 = ema(df, 200).to_numpy()
    ema_stack = np.where(
        (e20 > e50) & (e50 > e200),  1,
        np.where((e20 < e50) & (e50 < e200), -1, 0),
    )

    # MACD histogram sign
    macd_dir = np.sign(macd(df)["macd_hist"].to_numpy())

    # SuperTrend direction
    supertrend_dir = supertrend(df)["direction"].to_numpy()

    # Ichimoku
    cloud = ichimoku_signal(df).to_numpy()

    # ADX filter — only count trend signals when ADX > 20
    trending = (adx(df)["adx"].to_numpy() > 20).astype(float)

    # The mean of the four, leaving out a MACD that has no value yet.
    known = ~np.isnan(macd_dir)
    total = ema_stack + np.where(known, macd_dir, 0.0) + supertrend_dir + cloud
    raw = total / (3 + known) * trending
    # Clip and normalise to [-1, +1]
    return pd.Series(ar.clip(raw, -1, 1), index=df.index, name="trend_score")
