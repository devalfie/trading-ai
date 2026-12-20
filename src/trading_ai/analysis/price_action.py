"""
trading_ai.analysis.price_action
=================================
Smart money / ICT-style price action analysis.

Detects:
  * Swing highs and lows
  * Support and resistance zones
  * Order Blocks (institutional footprints)
  * Fair Value Gaps (imbalances)
  * Liquidity sweeps (stop hunts)
  * Market structure breaks (CHoCH / BOS)
  * Breakout signals

All detectors return Series/DataFrames aligned to the input index.
"""

from __future__ import annotations

import numpy as np
import pandas as pd


# ══════════════════════════════════════════════════════════════
#  Swing High / Low Detection
# ══════════════════════════════════════════════════════════════

def swing_highs(df: pd.DataFrame, left: int = 3, right: int = 3) -> pd.Series:
    """
    Detect swing highs: bars whose high is higher than `left` preceding
    and `right` succeeding bars.

    Returns a boolean Series — True at swing high bars.
    Note: last `right` bars will always be NaN/False.
    """
    high = df["high"]
    # Max over [i-left, i+right]: trailing window of size left+right+1 shifted back by `right`.
    window_max = high.rolling(left + right + 1).max().shift(-right)
    return (high == window_max).fillna(False).astype(bool).rename("swing_high")


def swing_lows(df: pd.DataFrame, left: int = 3, right: int = 3) -> pd.Series:
    """Detect swing lows — the inverse of swing highs."""
    low = df["low"]
    window_min = low.rolling(left + right + 1).min().shift(-right)
    return (low == window_min).fillna(False).astype(bool).rename("swing_low")


def pivot_prices(
    df: pd.DataFrame,
    left: int = 3,
    right: int = 3,
) -> dict[str, list[float]]:
    """
    Return lists of recent swing high and low prices.

    Returns
    -------
    {'highs': [...], 'lows': [...]}  most recent first
    """
    sh = swing_highs(df, left, right)
    sl = swing_lows(df, left, right)

    highs = df.loc[sh, "high"].values[::-1].tolist()
    lows  = df.loc[sl, "low"].values[::-1].tolist()

    return {"highs": highs, "lows": lows}


# ══════════════════════════════════════════════════════════════
#  Support & Resistance Zones
# ══════════════════════════════════════════════════════════════

def support_resistance_zones(
    df: pd.DataFrame,
    left: int = 3,
    right: int = 3,
    tolerance_pct: float = 0.5,
    min_touches: int = 2,
) -> list[dict]:
    """
    Cluster swing highs/lows into S/R zones.

    Two pivots are in the same zone if they're within `tolerance_pct`%
    of each other.  Only zones tested at least `min_touches` times are returned.

    Returns
    -------
    list of dicts: {
        'price'   : float  (zone centre price)
        'upper'   : float
        'lower'   : float
        'touches' : int
        'type'    : 'resistance' | 'support'
        'strength': float  (touches / distance from current price)
    }
    """
    sh = swing_highs(df, left, right)
    sl = swing_lows(df, left, right)

    pivots: list[tuple[str, float]] = []
    pivots += [("resistance", p) for p in df.loc[sh, "high"].values]
    pivots += [("support",    p) for p in df.loc[sl, "low"].values]

    # Cluster nearby pivots
    zones: list[dict] = []
    used  = [False] * len(pivots)
    tol   = tolerance_pct / 100

    for i, (pivot_type, price) in enumerate(pivots):
        if used[i]:
            continue
        cluster_prices = [price]
        for j, (_, other_price) in enumerate(pivots):
            if i == j or used[j]:
                continue
            if abs(other_price - price) / price <= tol:
                cluster_prices.append(other_price)
                used[j] = True

        used[i] = True
        if len(cluster_prices) >= min_touches:
            zone_mid   = float(np.mean(cluster_prices))
            zone_range = float(np.std(cluster_prices)) or zone_mid * tol

            current_price = float(df["close"].iloc[-1])
            distance = abs(current_price - zone_mid) / current_price
            strength = len(cluster_prices) / max(distance, 0.001)

            zones.append({
                "price":    zone_mid,
                "upper":    zone_mid + zone_range,
                "lower":    zone_mid - zone_range,
                "touches":  len(cluster_prices),
                "type":     pivot_type,
                "strength": strength,
            })

    zones.sort(key=lambda z: z["strength"], reverse=True)
    return zones


def nearest_sr_zone(
    price: float,
    zones: list[dict],
) -> tuple[dict | None, dict | None]:
    """
    Return (nearest_support, nearest_resistance) zones below and above price.
    """
    supports = [z for z in zones if z["type"] == "support" and z["price"] < price]
    resistances = [z for z in zones if z["type"] == "resistance" and z["price"] > price]

    nearest_sup = max(supports,    key=lambda z: z["price"], default=None)
    nearest_res = min(resistances, key=lambda z: z["price"], default=None)

    return nearest_sup, nearest_res


# ══════════════════════════════════════════════════════════════
#  Order Blocks
# ══════════════════════════════════════════════════════════════

def order_blocks(
    df: pd.DataFrame,
    lookback: int = 30,
    min_body_pct: float = 0.6,
) -> list[dict]:
    """
    Detect Order Blocks — the last bearish candle before a bullish impulse
    (bullish OB) or the last bullish candle before a bearish impulse (bearish OB).

    Order blocks represent institutional order accumulation zones and often
    act as high-probability support/resistance upon retest.

    Parameters
    ----------
    lookback      : Number of recent bars to analyse
    min_body_pct  : Minimum body-to-range ratio to qualify as an OB

    Returns list of dicts:
    {
      'type'   : 'bullish' | 'bearish'
      'top'    : float
      'bottom' : float
      'idx'    : pd.Timestamp
      'tested' : bool   (True if price has since retested this block)
    }
    """
    recent = df.tail(lookback).copy()
    recent["body"]  = abs(recent["close"] - recent["open"])
    recent["range"] = recent["high"] - recent["low"]
    recent["body_pct"] = recent["body"] / recent["range"].replace(0, np.nan)

    blocks: list[dict] = []
    closes = recent["close"].values

    for i in range(1, len(recent) - 1):
        row = recent.iloc[i]
        prev_close = closes[i - 1]

        if row["body_pct"] < min_body_pct:
            continue

        is_bullish_candle = row["close"] > row["open"]
        is_bearish_candle = row["close"] < row["open"]

        # Look for impulsive move after this candle
        next_close = closes[i + 1] if i + 1 < len(recent) else closes[i]
        move_pct   = (next_close - row["close"]) / row["close"]

        # Bullish OB: bearish candle followed by strong upward move
        if is_bearish_candle and move_pct > 0.003:
            tested = float(recent["low"].iloc[i + 1:].min()) <= row["high"]
            blocks.append({
                "type":    "bullish",
                "top":     float(row["open"]),
                "bottom":  float(row["close"]),
                "idx":     recent.index[i],
                "tested":  tested,
            })

        # Bearish OB: bullish candle followed by strong downward move
        elif is_bullish_candle and move_pct < -0.003:
            tested = float(recent["high"].iloc[i + 1:].max()) >= row["low"]
            blocks.append({
                "type":    "bearish",
                "top":     float(row["close"]),
                "bottom":  float(row["open"]),
                "idx":     recent.index[i],
                "tested":  tested,
            })

    return blocks


# ══════════════════════════════════════════════════════════════
#  Fair Value Gaps (FVG / Imbalances)
# ══════════════════════════════════════════════════════════════

def fair_value_gaps(df: pd.DataFrame, min_gap_pct: float = 0.1) -> list[dict]:
    """
    Detect Fair Value Gaps — three-bar imbalances where the market moved
    so fast there was no two-way price discovery.

    Bullish FVG : low[i] > high[i-2]  (gap between candle i-2 and i)
    Bearish FVG : high[i] < low[i-2]

    Parameters
    ----------
    min_gap_pct : Minimum gap size as % of mid price to filter noise

    Returns list of dicts:
    {
      'type'   : 'bullish' | 'bearish'
      'top'    : float
      'bottom' : float
      'idx'    : pd.Timestamp  (middle candle)
      'filled' : bool   (True if price has since closed the gap)
    }
    """
    fvgs: list[dict] = []

    for i in range(2, len(df)):
        bar0 = df.iloc[i - 2]  # first bar
        bar1 = df.iloc[i - 1]  # middle bar (source of momentum)
        bar2 = df.iloc[i]      # third bar

        mid = (bar1["high"] + bar1["low"]) / 2

        # Bullish FVG
        if bar2["low"] > bar0["high"]:
            gap_pct = (bar2["low"] - bar0["high"]) / mid * 100
            if gap_pct >= min_gap_pct:
                top    = float(bar2["low"])
                bottom = float(bar0["high"])
                # Filled if any subsequent close is inside the gap
                filled = (df["close"].iloc[i + 1:] < top).any() and \
                         (df["close"].iloc[i + 1:] > bottom).any()
                fvgs.append({
                    "type":   "bullish",
                    "top":    top,
                    "bottom": bottom,
                    "idx":    df.index[i - 1],
                    "filled": bool(filled),
                })

        # Bearish FVG
        elif bar2["high"] < bar0["low"]:
            gap_pct = (bar0["low"] - bar2["high"]) / mid * 100
            if gap_pct >= min_gap_pct:
                top    = float(bar0["low"])
                bottom = float(bar2["high"])
                filled = (df["close"].iloc[i + 1:] > bottom).any() and \
                         (df["close"].iloc[i + 1:] < top).any()
                fvgs.append({
                    "type":   "bearish",
                    "top":    top,
                    "bottom": bottom,
                    "idx":    df.index[i - 1],
                    "filled": bool(filled),
                })

    return fvgs


# ══════════════════════════════════════════════════════════════
#  Liquidity Sweeps
# ══════════════════════════════════════════════════════════════

def liquidity_sweeps(
    df: pd.DataFrame,
    swing_left: int = 5,
    swing_right: int = 5,
) -> pd.DataFrame:
    """
    Detect liquidity sweep bars — wicks that pierce a swing high/low
    then reverse sharply (stop hunts / false breakouts).

    Returns columns: bull_sweep (swept lows), bear_sweep (swept highs)
    """
    sh = swing_highs(df, swing_left, swing_right)
    sl = swing_lows(df, swing_left, swing_right)

    h = df["high"].to_numpy(dtype=float)
    lo = df["low"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    sh_pos = np.flatnonzero(sh.to_numpy())
    sl_pos = np.flatnonzero(sl.to_numpy())
    n = len(df)
    bull = np.zeros(n, dtype=bool)
    bear = np.zeros(n, dtype=bool)

    for i in range(swing_left + swing_right + 1, n):
        # A swing at bar j is only *known* once `swing_right` later bars exist,
        # so at bar i only swings with j <= i - swing_right may be used.
        cutoff = i - swing_right
        lows = lo[sl_pos[sl_pos <= cutoff][-10:]]
        highs = h[sh_pos[sh_pos <= cutoff][-10:]]
        bull[i] = bool(np.any((lo[i] < lows) & (c[i] > lows)))
        bear[i] = bool(np.any((h[i] > highs) & (c[i] < highs)))

    bull_sweep = pd.Series(bull, index=df.index)
    bear_sweep = pd.Series(bear, index=df.index)

    return pd.DataFrame({
        "bull_sweep": bull_sweep,
        "bear_sweep": bear_sweep,
    }, index=df.index)


# ══════════════════════════════════════════════════════════════
#  Market Structure (BOS / CHoCH)
# ══════════════════════════════════════════════════════════════

def market_structure(df: pd.DataFrame, swing_left: int = 3, swing_right: int = 3) -> pd.DataFrame:
    """
    Detect Break of Structure (BOS) and Change of Character (CHoCH).

    BOS (bullish)  : price closes above a prior swing high → trend continuation
    BOS (bearish)  : price closes below a prior swing low  → trend continuation
    CHoCH (bullish): in a downtrend, price closes above prior swing high → reversal
    CHoCH (bearish): in an uptrend, price closes below prior swing low  → reversal

    Returns columns: bos_bull, bos_bear, choch_bull, choch_bear
    """
    sh_mask = swing_highs(df, swing_left, swing_right)
    sl_mask = swing_lows(df, swing_left, swing_right)

    bos_bull   = pd.Series(False, index=df.index)
    bos_bear   = pd.Series(False, index=df.index)
    choch_bull = pd.Series(False, index=df.index)
    choch_bear = pd.Series(False, index=df.index)

    swing_high_vals = df.loc[sh_mask, "high"].to_dict()
    swing_low_vals  = df.loc[sl_mask, "low"].to_dict()

    prev_highs: list[float] = []
    prev_lows:  list[float] = []

    for i, (idx, row) in enumerate(df.iterrows()):
        close = row["close"]

        # Check swing registry at this bar
        if sh_mask.loc[idx]:
            prev_highs.append(row["high"])
        if sl_mask.loc[idx]:
            prev_lows.append(row["low"])

        if not prev_highs or not prev_lows:
            continue

        last_high = prev_highs[-1] if len(prev_highs) >= 1 else None
        last_low  = prev_lows[-1]  if len(prev_lows)  >= 1 else None

        if last_high and close > last_high:
            bos_bull.loc[idx] = True

        if last_low and close < last_low:
            bos_bear.loc[idx] = True

    return pd.DataFrame({
        "bos_bull":   bos_bull,
        "bos_bear":   bos_bear,
        "choch_bull": choch_bull,
        "choch_bear": choch_bear,
    }, index=df.index)


# ══════════════════════════════════════════════════════════════
#  Breakout Detection
# ══════════════════════════════════════════════════════════════

def breakout_signal(
    df: pd.DataFrame,
    lookback: int = 20,
    volume_confirm: bool = True,
) -> pd.Series:
    """
    Detect breakouts above/below rolling high/low with optional volume confirmation.

    Returns +1 (bullish breakout), -1 (bearish breakdown), 0 (none).
    """
    roll_high = df["high"].rolling(lookback).max().shift(1)
    roll_low  = df["low"].rolling(lookback).min().shift(1)
    avg_vol   = df["volume"].rolling(lookback).mean()

    breakout = pd.Series(0, index=df.index, name="breakout")

    bull = df["close"] > roll_high
    bear = df["close"] < roll_low

    if volume_confirm:
        high_vol = df["volume"] > avg_vol * 1.5
        bull = bull & high_vol
        bear = bear & high_vol

    breakout[bull] =  1
    breakout[bear] = -1
    return breakout
