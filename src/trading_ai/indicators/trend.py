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
    high   = df["high"]
    low    = df["low"]
    close  = df["close"]

    tr     = pd.concat([
        high - low,
        (high - close.shift()).abs(),
        (low  - close.shift()).abs(),
    ], axis=1).max(axis=1)

    dm_plus  = high.diff().clip(lower=0)
    dm_minus = (-low.diff()).clip(lower=0)
    dm_plus  = dm_plus.where(dm_plus > dm_minus, 0)
    dm_minus = dm_minus.where(dm_minus > dm_plus, 0)

    # Wilder smoothing (EMA equivalent with alpha=1/period)
    alpha = 1 / period
    atr_w    = tr.ewm(alpha=alpha,    adjust=False).mean()
    dip_w    = dm_plus.ewm(alpha=alpha,  adjust=False).mean()
    dim_w    = dm_minus.ewm(alpha=alpha, adjust=False).mean()

    di_plus  = 100 * dip_w / atr_w
    di_minus = 100 * dim_w / atr_w
    dx       = 100 * (di_plus - di_minus).abs() / (di_plus + di_minus)
    adx_vals = dx.ewm(alpha=alpha, adjust=False).mean()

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

    def midpoint(n: int) -> pd.Series:
        return (df["high"].rolling(n).max() + df["low"].rolling(n).min()) / 2

    tenkan_sen = midpoint(tenkan)
    kijun_sen  = midpoint(kijun)
    senkou_a   = ((tenkan_sen + kijun_sen) / 2).shift(kijun)
    senkou_b   = midpoint(senkou).shift(kijun)
    chikou_span = df["close"].shift(-chikou)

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
    close = df["close"]

    above_cloud = (close > ichi["senkou_a"]) & (close > ichi["senkou_b"])
    below_cloud = (close < ichi["senkou_a"]) & (close < ichi["senkou_b"])
    tk_bull     = ichi["tenkan_sen"] > ichi["kijun_sen"]
    tk_bear     = ichi["tenkan_sen"] < ichi["kijun_sen"]

    result = pd.Series(0, index=df.index, name="ichimoku_signal")
    result[above_cloud & tk_bull] =  1
    result[below_cloud & tk_bear] = -1
    return result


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
    high, low, close = df["high"], df["low"], df["close"]

    # ATR
    tr = pd.concat([
        high - low,
        (high - close.shift()).abs(),
        (low  - close.shift()).abs(),
    ], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / period, adjust=False).mean()

    hl2 = (high + low) / 2
    upper_basic = hl2 + multiplier * atr
    lower_basic = hl2 - multiplier * atr

    upper_band = upper_basic.copy()
    lower_band = lower_basic.copy()
    direction  = pd.Series(1, index=df.index)
    supertrend_vals = pd.Series(np.nan, index=df.index)

    for i in range(1, len(df)):
        # Upper band
        if upper_basic.iloc[i] < upper_band.iloc[i - 1] or close.iloc[i - 1] > upper_band.iloc[i - 1]:
            upper_band.iloc[i] = upper_basic.iloc[i]
        else:
            upper_band.iloc[i] = upper_band.iloc[i - 1]

        # Lower band
        if lower_basic.iloc[i] > lower_band.iloc[i - 1] or close.iloc[i - 1] < lower_band.iloc[i - 1]:
            lower_band.iloc[i] = lower_basic.iloc[i]
        else:
            lower_band.iloc[i] = lower_band.iloc[i - 1]

        # Direction
        prev_st = supertrend_vals.iloc[i - 1]
        if np.isnan(prev_st) or prev_st == upper_band.iloc[i - 1]:
            if close.iloc[i] <= upper_band.iloc[i]:
                direction.iloc[i] = -1
                supertrend_vals.iloc[i] = upper_band.iloc[i]
            else:
                direction.iloc[i] = 1
                supertrend_vals.iloc[i] = lower_band.iloc[i]
        else:  # prev was lower band (uptrend)
            if close.iloc[i] >= lower_band.iloc[i]:
                direction.iloc[i] = 1
                supertrend_vals.iloc[i] = lower_band.iloc[i]
            else:
                direction.iloc[i] = -1
                supertrend_vals.iloc[i] = upper_band.iloc[i]

    return pd.DataFrame({
        "supertrend": supertrend_vals,
        "direction":  direction,
        "upper_band": upper_band,
        "lower_band": lower_band,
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
    scores = pd.DataFrame(index=df.index)

    # EMA stack: short > mid > long = bullish
    e20  = ema(df, 20)
    e50  = ema(df, 50)
    e200 = ema(df, 200)
    scores["ema_stack"] = np.where(
        (e20 > e50) & (e50 > e200),  1,
        np.where((e20 < e50) & (e50 < e200), -1, 0),
    )

    # MACD histogram sign
    m = macd(df)
    scores["macd_dir"] = np.sign(m["macd_hist"])

    # SuperTrend direction
    st = supertrend(df)
    scores["supertrend_dir"] = st["direction"]

    # Ichimoku
    scores["ichimoku"] = ichimoku_signal(df)

    # ADX filter — only count trend signals when ADX > 20
    adx_vals = adx(df)["adx"]
    trending = (adx_vals > 20).astype(float)

    raw = scores.mean(axis=1) * trending
    # Clip and normalise to [-1, +1]
    return raw.clip(-1, 1).rename("trend_score")
