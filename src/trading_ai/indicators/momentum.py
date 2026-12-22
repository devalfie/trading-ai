"""
trading_ai.indicators.momentum
===============================
Oscillator-based momentum indicators.

Included: RSI, Stochastic RSI, Stochastic %K/%D, CCI, Williams %R,
Money Flow Index, Ultimate Oscillator, Rate of Change, and a
composite momentum score.

All functions follow the same contract as indicators.trend:
  - Pure functions, no mutation
  - Vectorised (no row-level Python loops unless strictly necessary)
  - Raise InsufficientDataError for short inputs
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from trading_ai.core.exceptions import InsufficientDataError


def _require_bars(df: pd.DataFrame, minimum: int, name: str) -> None:
    if len(df) < minimum:
        raise InsufficientDataError(required=minimum, available=len(df), indicator=name)


# ══════════════════════════════════════════════════════════════
#  RSI
# ══════════════════════════════════════════════════════════════

def rsi(df: pd.DataFrame, period: int = 14, col: str = "close") -> pd.Series:
    """
    Relative Strength Index (Wilder smoothed).

    Returns values in [0, 100].
    Oversold: RSI < 30.  Overbought: RSI > 70.
    """
    _require_bars(df, period + 1, f"RSI({period})")
    delta = df[col].diff()
    gain  = delta.clip(lower=0)
    loss  = (-delta).clip(lower=0)

    # Wilder's EMA (alpha = 1/period)
    avg_gain = gain.ewm(alpha=1 / period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / period, adjust=False).mean()

    rs = avg_gain / avg_loss.replace(0, np.nan)
    return (100 - 100 / (1 + rs)).rename(f"rsi_{period}")


def rsi_signal(
    df: pd.DataFrame,
    period: int = 14,
    oversold: float = 30,
    overbought: float = 70,
) -> pd.Series:
    """
    Returns +1 when RSI crosses above oversold, -1 when crosses below overbought.
    0 otherwise.
    """
    r = rsi(df, period)
    signal = pd.Series(0, index=df.index, name="rsi_signal")
    signal[(r < oversold) & (r.shift() >= oversold)] = 1   # cross into oversold → buy
    signal[(r > overbought) & (r.shift() <= overbought)] = -1
    return signal


def rsi_divergence(df: pd.DataFrame, period: int = 14, lookback: int = 20) -> pd.Series:
    """
    Detect bullish/bearish RSI divergence over a rolling window.

    Bullish divergence: price makes lower low but RSI makes higher low → +1
    Bearish divergence: price makes higher high but RSI makes lower high → -1
    """
    r = rsi(df, period)
    close = df["close"]
    result = pd.Series(0, index=df.index, name="rsi_divergence")

    for i in range(lookback, len(df)):
        price_slice = close.iloc[i - lookback:i + 1]
        rsi_slice   = r.iloc[i - lookback:i + 1]

        price_low_now  = price_slice.iloc[-1] == price_slice.min()
        price_high_now = price_slice.iloc[-1] == price_slice.max()

        if price_low_now and rsi_slice.iloc[-1] > rsi_slice.min():
            result.iloc[i] =  1   # bullish divergence
        elif price_high_now and rsi_slice.iloc[-1] < rsi_slice.max():
            result.iloc[i] = -1   # bearish divergence

    return result


# ══════════════════════════════════════════════════════════════
#  Stochastic Oscillator
# ══════════════════════════════════════════════════════════════

def stochastic(
    df: pd.DataFrame,
    k_period: int = 14,
    d_period: int = 3,
    smooth_k: int = 3,
) -> pd.DataFrame:
    """
    Stochastic Oscillator %K and %D.

    Returns DataFrame with columns: stoch_k, stoch_d
    Oversold: < 20.  Overbought: > 80.
    """
    _require_bars(df, k_period + d_period, "Stochastic")
    lowest_low   = df["low"].rolling(k_period).min()
    highest_high = df["high"].rolling(k_period).max()

    raw_k = 100 * (df["close"] - lowest_low) / (highest_high - lowest_low)
    k = raw_k.rolling(smooth_k).mean()
    d = k.rolling(d_period).mean()

    return pd.DataFrame({"stoch_k": k, "stoch_d": d}, index=df.index)


def stoch_rsi(
    df: pd.DataFrame,
    rsi_period:   int = 14,
    stoch_period: int = 14,
    k_smooth:     int = 3,
    d_smooth:     int = 3,
) -> pd.DataFrame:
    """
    Stochastic RSI — applies stochastic formula to RSI values.
    More sensitive than standard RSI for spotting extremes.

    Returns columns: stochrsi_k, stochrsi_d
    """
    _require_bars(df, rsi_period + stoch_period + k_smooth, "StochRSI")
    r = rsi(df, rsi_period)
    r_min = r.rolling(stoch_period).min()
    r_max = r.rolling(stoch_period).max()
    stochrsi = 100 * (r - r_min) / (r_max - r_min)
    k = stochrsi.rolling(k_smooth).mean()
    d = k.rolling(d_smooth).mean()
    return pd.DataFrame({"stochrsi_k": k, "stochrsi_d": d}, index=df.index)


# ══════════════════════════════════════════════════════════════
#  CCI — Commodity Channel Index
# ══════════════════════════════════════════════════════════════

def cci(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    Commodity Channel Index.

    CCI > +100 : potential overbought / trend entry
    CCI < -100 : potential oversold / trend entry
    """
    _require_bars(df, period, f"CCI({period})")
    tp = (df["high"] + df["low"] + df["close"]) / 3
    sma_tp = tp.rolling(period).mean()
    # Mean absolute deviation over each window, vectorised (bit-identical to
    # rolling().apply(lambda x: np.abs(x - x.mean()).mean()), ~20x faster).
    values = tp.to_numpy(dtype=float)
    mad_arr = np.full(len(values), np.nan)
    if len(values) >= period:
        win = np.lib.stride_tricks.sliding_window_view(values, period)
        mad_arr[period - 1:] = np.abs(win - win.mean(axis=1, keepdims=True)).mean(axis=1)
    mad = pd.Series(mad_arr, index=tp.index)
    return ((tp - sma_tp) / (0.015 * mad)).rename(f"cci_{period}")


# ══════════════════════════════════════════════════════════════
#  Williams %R
# ══════════════════════════════════════════════════════════════

def williams_r(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """
    Williams %R in [-100, 0].
    Overbought: > -20.  Oversold: < -80.
    """
    _require_bars(df, period, f"Williams%R({period})")
    highest_high = df["high"].rolling(period).max()
    lowest_low   = df["low"].rolling(period).min()
    wr = -100 * (highest_high - df["close"]) / (highest_high - lowest_low)
    return wr.rename(f"williams_r_{period}")


# ══════════════════════════════════════════════════════════════
#  Money Flow Index
# ══════════════════════════════════════════════════════════════

def mfi(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """
    Money Flow Index — RSI weighted by volume.
    Requires 'volume' column.

    Overbought: > 80.  Oversold: < 20.
    """
    _require_bars(df, period + 1, f"MFI({period})")
    tp  = (df["high"] + df["low"] + df["close"]) / 3
    rmf = tp * df["volume"]   # raw money flow

    pos_mf = rmf.where(tp > tp.shift(), 0)
    neg_mf = rmf.where(tp < tp.shift(), 0)

    pos_sum = pos_mf.rolling(period).sum()
    neg_sum = neg_mf.rolling(period).sum()

    mfr = pos_sum / neg_sum.replace(0, np.nan)
    return (100 - 100 / (1 + mfr)).rename(f"mfi_{period}")


# ══════════════════════════════════════════════════════════════
#  Rate of Change
# ══════════════════════════════════════════════════════════════

def roc(df: pd.DataFrame, period: int = 10, col: str = "close") -> pd.Series:
    """Rate of Change (%) = (close / close[n] - 1) * 100."""
    _require_bars(df, period + 1, f"ROC({period})")
    return (df[col].pct_change(period) * 100).rename(f"roc_{period}")


# ══════════════════════════════════════════════════════════════
#  Ultimate Oscillator
# ══════════════════════════════════════════════════════════════

def ultimate_oscillator(
    df: pd.DataFrame,
    fast: int = 7,
    mid:  int = 14,
    slow: int = 28,
) -> pd.Series:
    """
    Ultimate Oscillator — combines three timeframes to reduce false signals.

    Overbought: > 70.  Oversold: < 30.
    """
    _require_bars(df, slow + 1, "UltimateOscillator")
    bp = df["close"] - pd.concat([df["low"], df["close"].shift()], axis=1).min(axis=1)
    tr = pd.concat([
        df["high"] - df["low"],
        (df["high"] - df["close"].shift()).abs(),
        (df["low"]  - df["close"].shift()).abs(),
    ], axis=1).max(axis=1)

    def avg(period: int) -> pd.Series:
        return bp.rolling(period).sum() / tr.rolling(period).sum()

    uo = 100 * (4 * avg(fast) + 2 * avg(mid) + avg(slow)) / 7
    return uo.rename("ultimate_oscillator")


# ══════════════════════════════════════════════════════════════
#  Composite Momentum Score
# ══════════════════════════════════════════════════════════════

def momentum_score(df: pd.DataFrame) -> pd.Series:
    """
    Composite momentum score in [-1, +1] combining RSI, Stochastic,
    CCI, Williams %R, and ROC.

    Negative → bearish momentum pressure
    Positive → bullish momentum pressure
    """
    r   = rsi(df, 14)
    sto = stochastic(df)["stoch_k"]
    c   = cci(df, 20)
    wr  = williams_r(df, 14)
    rc  = roc(df, 10)

    # Normalise each to [-1, +1]
    rsi_n  = (r   - 50) / 50
    sto_n  = (sto - 50) / 50
    cci_n  = c.clip(-200, 200) / 200
    wr_n   = (wr  + 50) / 50    # wr is [-100,0], centre at -50
    roc_n  = rc.clip(-10, 10) / 10

    raw = (rsi_n + sto_n + cci_n + wr_n + roc_n) / 5
    return raw.clip(-1, 1).rename("momentum_score")
