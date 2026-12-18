"""
trading_ai.indicators.fibonacci
================================
Fibonacci retracement, extension, and fan levels.

Fibonacci levels (0.236, 0.382, 0.5, 0.618, 0.786) act as
natural support / resistance derived from the golden ratio.

Functions
---------
retracements  : Static levels between a swing high and swing low
extensions    : Projected targets beyond the original range
auto_levels   : Auto-detect swings and compute levels dynamically
pivot_points  : Classic daily pivot points (floor trader's method)
"""

from __future__ import annotations

import numpy as np
import pandas as pd


# Standard Fibonacci ratios
FIB_RETRACEMENTS = [0.0, 0.236, 0.382, 0.5, 0.618, 0.786, 1.0]
FIB_EXTENSIONS   = [1.0, 1.272, 1.414, 1.618, 2.0, 2.618]


def retracements(
    high: float,
    low: float,
    direction: str = "up",
) -> dict[str, float]:
    """
    Calculate Fibonacci retracement levels between a swing high and swing low.

    Parameters
    ----------
    high      : Swing high price
    low       : Swing low price
    direction : 'up'   → measure downward pullback from high
                'down' → measure upward pullback from low

    Returns
    -------
    Dict mapping level label → price
    Example: {'0.0%': 150.0, '23.6%': 144.6, ..., '100.0%': 120.0}
    """
    diff = high - low
    levels: dict[str, float] = {}

    if direction == "up":
        for ratio in FIB_RETRACEMENTS:
            price = high - ratio * diff
            levels[f"{ratio * 100:.1f}%"] = round(price, 4)
    else:
        for ratio in FIB_RETRACEMENTS:
            price = low + ratio * diff
            levels[f"{ratio * 100:.1f}%"] = round(price, 4)

    return levels


def extensions(
    high: float,
    low: float,
    direction: str = "up",
) -> dict[str, float]:
    """
    Calculate Fibonacci extension levels — projected targets beyond the range.

    Parameters
    ----------
    direction : 'up'   → extension targets above the high
                'down' → extension targets below the low
    """
    diff = high - low
    levels: dict[str, float] = {}

    if direction == "up":
        for ratio in FIB_EXTENSIONS:
            price = low + ratio * diff
            levels[f"{ratio * 100:.1f}%"] = round(price, 4)
    else:
        for ratio in FIB_EXTENSIONS:
            price = high - ratio * diff
            levels[f"{ratio * 100:.1f}%"] = round(price, 4)

    return levels


def auto_levels(
    df: pd.DataFrame,
    lookback: int = 50,
) -> dict[str, float]:
    """
    Automatically detect swing high and low over `lookback` bars
    then return Fibonacci retracement levels.

    Uses a simple argmax/argmin approach — for production use
    swing_highs/swing_lows from price_action.py for more robustness.
    """
    window = df.tail(lookback)
    swing_high = float(window["high"].max())
    swing_low  = float(window["low"].min())

    high_idx = window["high"].idxmax()
    low_idx  = window["low"].idxmin()

    # Determine direction from which swing came first
    if pd.Timestamp(high_idx) > pd.Timestamp(low_idx):
        direction = "up"    # low before high → we're in uptrend, look for retracement down
    else:
        direction = "down"

    return retracements(swing_high, swing_low, direction)


def nearest_fib_level(
    price: float,
    fib_levels: dict[str, float],
    threshold_pct: float = 0.5,
) -> tuple[str, float] | None:
    """
    Return the nearest Fibonacci level label and price if within threshold_pct%.

    Example:
        levels = retracements(150, 120)
        result = nearest_fib_level(127.1, levels)
        → ("78.6%", 126.4)  # or None if too far away
    """
    best_label  = None
    best_price  = None
    best_dist   = float("inf")

    for label, level_price in fib_levels.items():
        dist_pct = abs(price - level_price) / level_price * 100
        if dist_pct < best_dist and dist_pct <= threshold_pct:
            best_dist  = dist_pct
            best_label = label
            best_price = level_price

    if best_label is None:
        return None
    return (best_label, best_price)  # type: ignore[return-value]


def pivot_points(df: pd.DataFrame) -> pd.DataFrame:
    """
    Classic floor-trader pivot points based on prior day OHLC.

    Requires daily (or higher) bar data.

    Returns columns: pivot, r1, r2, r3, s1, s2, s3
    where R = Resistance, S = Support.
    """
    h = df["high"]
    l = df["low"]
    c = df["close"]

    pivot = (h + l + c) / 3

    r1 = 2 * pivot - l
    s1 = 2 * pivot - h
    r2 = pivot + (h - l)
    s2 = pivot - (h - l)
    r3 = h + 2 * (pivot - l)
    s3 = l - 2 * (h - pivot)

    return pd.DataFrame({
        "pivot": pivot,
        "r1": r1, "r2": r2, "r3": r3,
        "s1": s1, "s2": s2, "s3": s3,
    }, index=df.index)


def fibonacci_fan(
    origin_price: float,
    target_price: float,
    bars_elapsed: int,
) -> dict[str, float]:
    """
    Fibonacci fan slopes from a pivot point.

    Returns the price at `bars_elapsed` bars out along each fan line.
    Useful for dynamic support/resistance over time.
    """
    total_move = target_price - origin_price
    lines: dict[str, float] = {}
    for ratio in [0.382, 0.5, 0.618]:
        slope = total_move * ratio / bars_elapsed
        price = origin_price + slope * bars_elapsed
        lines[f"fan_{ratio:.3f}"] = round(price, 4)
    return lines
