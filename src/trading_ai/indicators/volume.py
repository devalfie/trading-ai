"""
trading_ai.indicators.volume
=============================
Volume-based indicators: VWAP, OBV, CMF, Volume Profile, A/D Line.

Volume confirms price moves — a breakout on high volume is far more
reliable than one on low volume. These indicators quantify that conviction.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from trading_ai.core.exceptions import InsufficientDataError
from trading_ai.indicators import arrays as ar


def _require_bars(df: pd.DataFrame, minimum: int, name: str) -> None:
    if len(df) < minimum:
        raise InsufficientDataError(required=minimum, available=len(df), indicator=name)


# ══════════════════════════════════════════════════════════════
#  VWAP — Volume-Weighted Average Price
# ══════════════════════════════════════════════════════════════

def vwap(df: pd.DataFrame, reset_daily: bool = True) -> pd.Series:
    """
    Volume-Weighted Average Price.

    Parameters
    ----------
    reset_daily : Reset cumulation at the start of each calendar day.
                  Set False for a rolling session VWAP.

    Returns
    -------
    pd.Series named 'vwap'

    Note: VWAP is most meaningful on intraday timeframes (M1–H1).
    On daily bars it degenerates to the typical-price weighted average.
    """
    tp = (df["high"] + df["low"] + df["close"]) / 3
    tpv = tp * df["volume"]

    if reset_daily and hasattr(df.index, "date"):
        day = pd.Series(df.index.date, index=df.index)
        cum_tpv = tpv.groupby(day).cumsum()
        cum_vol = df["volume"].groupby(day).cumsum()
    else:
        cum_tpv = tpv.cumsum()
        cum_vol = df["volume"].cumsum()

    return (cum_tpv / cum_vol).rename("vwap")


def vwap_bands(
    df: pd.DataFrame,
    n_std: float = 1.0,
    period: int = 20,
) -> pd.DataFrame:
    """
    VWAP with upper/lower standard-deviation bands.

    Returns columns: vwap, vwap_upper, vwap_lower
    """
    _require_bars(df, period, "VWAP_Bands")
    v = vwap(df, reset_daily=False)
    tp = (df["high"] + df["low"] + df["close"]) / 3
    squared_dev = ((tp - v) ** 2 * df["volume"]).rolling(period).sum()
    cum_vol     = df["volume"].rolling(period).sum()
    std         = np.sqrt(squared_dev / cum_vol)

    return pd.DataFrame({
        "vwap":       v,
        "vwap_upper": v + n_std * std,
        "vwap_lower": v - n_std * std,
    }, index=df.index)


# ══════════════════════════════════════════════════════════════
#  On-Balance Volume
# ══════════════════════════════════════════════════════════════

def obv(df: pd.DataFrame) -> pd.Series:
    """
    On-Balance Volume — cumulative volume with direction from price.

    Rising OBV with rising price: healthy uptrend.
    Falling OBV with rising price: divergence (bearish warning).
    """
    close = ar.values(df, "close")
    direction = np.sign(close - ar.shift(close))
    direction = np.where(np.isnan(direction), 0.0, direction)
    flow = pd.Series(direction * ar.values(df, "volume"), index=df.index, name="obv")
    return flow.cumsum()


def obv_signal(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    OBV above its SMA → bullish (+1).  Below → bearish (-1).
    """
    o = obv(df).to_numpy(dtype=float)
    o_sma = ar.rolling_mean(o, period)
    result = np.where(o < o_sma, -1, np.where(o > o_sma, 1, 0))
    return pd.Series(result.astype(np.int64), index=df.index, name="obv_signal")


# ══════════════════════════════════════════════════════════════
#  Chaikin Money Flow
# ══════════════════════════════════════════════════════════════

def cmf(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    Chaikin Money Flow in [-1, +1].

    > 0 : buying pressure    < 0 : selling pressure
    > +0.25 : strong buying  < -0.25 : strong selling
    """
    _require_bars(df, period, f"CMF({period})")
    high, low, close = ar.values(df, "high"), ar.values(df, "low"), ar.values(df, "close")
    volume = ar.values(df, "volume")
    with np.errstate(divide="ignore", invalid="ignore"):
        clv = ((close - low) - (high - close)) / (high - low)
        out = ar.rolling_sum(clv * volume, period) / ar.rolling_sum(volume, period)
    return pd.Series(out, index=df.index, name=f"cmf_{period}")


# ══════════════════════════════════════════════════════════════
#  Accumulation / Distribution Line
# ══════════════════════════════════════════════════════════════

def ad_line(df: pd.DataFrame) -> pd.Series:
    """
    Accumulation/Distribution Line — measures supply vs demand.

    Rising A/D + rising price : confirming uptrend.
    Falling A/D + rising price : bearish divergence.
    """
    clv = ((df["close"] - df["low"]) - (df["high"] - df["close"])) / (df["high"] - df["low"])
    return (clv * df["volume"]).cumsum().rename("ad_line")


# ══════════════════════════════════════════════════════════════
#  Volume Profile (simplified Point-of-Control)
# ══════════════════════════════════════════════════════════════

def volume_profile(
    df: pd.DataFrame,
    bins: int = 50,
) -> pd.DataFrame:
    """
    Simplified Volume Profile — histogram of volume at price levels.

    Returns a DataFrame with columns:
      price_level : mid-price of each bin
      volume      : total volume traded at that level
      pct_vol     : percentage of total volume
    Index: bin number

    The Point-of-Control (POC) is the level with highest volume.

    Usage:
        vp = volume_profile(df)
        poc = vp.loc[vp['volume'].idxmax(), 'price_level']
    """
    price_min = df["low"].min()
    price_max = df["high"].max()

    bins_arr = np.linspace(price_min, price_max, bins + 1)
    volume_at_level = np.zeros(bins)

    for _, row in df.iterrows():
        # Distribute bar volume uniformly across its price range
        bar_lo, bar_hi, vol = row["low"], row["high"], row["volume"]
        if bar_hi == bar_lo:
            continue
        for j in range(bins):
            lo, hi = bins_arr[j], bins_arr[j + 1]
            overlap = max(0, min(bar_hi, hi) - max(bar_lo, lo))
            volume_at_level[j] += vol * overlap / (bar_hi - bar_lo)

    mid_prices = (bins_arr[:-1] + bins_arr[1:]) / 2
    total_vol  = volume_at_level.sum()

    return pd.DataFrame({
        "price_level": mid_prices,
        "volume":      volume_at_level,
        "pct_vol":     volume_at_level / total_vol * 100 if total_vol > 0 else 0,
    })


def poc(df: pd.DataFrame, bins: int = 50) -> float:
    """Return the Point-of-Control price (highest-volume price level)."""
    vp = volume_profile(df, bins)
    return float(vp.loc[vp["volume"].idxmax(), "price_level"])


def value_area(
    df: pd.DataFrame,
    bins: int = 50,
    pct: float = 70.0,
) -> tuple[float, float]:
    """
    Return (VAL, VAH) — Value Area Low and High containing `pct`% of volume.
    Default 70% mirrors the standard Value Area used in Volume Profile / TPO.
    """
    vp = volume_profile(df, bins).sort_values("volume", ascending=False)
    target = vp["volume"].sum() * pct / 100
    cumulative = 0.0
    included_levels = []

    for _, row in vp.iterrows():
        cumulative += row["volume"]
        included_levels.append(row["price_level"])
        if cumulative >= target:
            break

    return float(min(included_levels)), float(max(included_levels))


# ══════════════════════════════════════════════════════════════
#  Volume Score
# ══════════════════════════════════════════════════════════════

def volume_score(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    Composite volume conviction score in [-1, +1].

    Positive: above-average buying volume confirming upward price.
    Negative: above-average selling volume confirming downward price.
    """
    _require_bars(df, period + 1, "VolumeScore")

    # Relative volume (current vs avg)
    volume     = ar.values(df, "volume")
    with np.errstate(divide="ignore", invalid="ignore"):
        rel_vol = ar.clip(volume / ar.rolling_mean(volume, period), 0, 3) / 3      # [0, 1]

    # Direction from CMF
    direction  = cmf(df, period).to_numpy()

    # OBV trend direction
    obv_dir    = obv_signal(df, period).to_numpy()

    out = ar.clip(direction * rel_vol + obv_dir * 0.3, -1, 1)
    return pd.Series(out, index=df.index, name="volume_score")
