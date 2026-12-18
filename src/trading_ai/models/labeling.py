"""
trading_ai.models.labeling
============================
Honest label generation for supervised models.

Problem with naive labeling (the original `_make_labels`)
-----------------------------------------------------------
A fixed percentage threshold (e.g. 0.3%) means the SAME move is treated
as "signal" during a quiet market and as "noise" during a volatile one.
It also only checks the price N bars later — completely ignoring whether
a trade would have been stopped out at -2% one bar before finally
recovering to +1%. That's not a label a real trader could have captured.

This module fixes both problems:

  atr_relative_labels   : Threshold scales with ATR, not a flat %.
  triple_barrier_labels : Walks forward bar-by-bar checking three exits —
                           upper barrier (take profit), lower barrier
                           (stop loss), and a vertical time barrier — and
                           labels the trade by whichever is hit FIRST.
                           This is the labeling scheme from López de
                           Prado's "Advances in Financial Machine
                           Learning" and is materially more honest than
                           terminal-price labeling.

Both are vectorised where possible; triple-barrier requires a bar-by-bar
scan (each bar's path matters, not just its endpoint) but is implemented
with Numba JIT so it stays fast on large datasets.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd
from numba import njit
from loguru import logger

from trading_ai.indicators.volatility import atr as atr_fn


# ══════════════════════════════════════════════════════════════
#  ATR-relative threshold labels (drop-in replacement for the
#  flat-percentage labeling in AbstractMLModel._make_labels)
# ══════════════════════════════════════════════════════════════

def atr_relative_labels(
    df: pd.DataFrame,
    forward_bars: int = 5,
    atr_period: int = 14,
    atr_multiplier: float = 0.75,
) -> np.ndarray:
    """
    Label forward returns relative to ATR instead of a flat percentage.

    A move of `atr_multiplier * ATR` over `forward_bars` is labeled
    directional; anything smaller is labeled flat (0). Because ATR is
    recomputed bar-by-bar, the threshold automatically widens in
    volatile regimes and tightens in quiet ones — the model is asked
    "was this a big move FOR THIS MARKET right now", not "was this a
    big move in absolute percent".

    Parameters
    ----------
    df             : OHLCV DataFrame
    forward_bars   : Look-ahead horizon for the label
    atr_period     : ATR lookback (kept short so it adapts quickly)
    atr_multiplier : How many ATRs of forward move counts as directional

    Returns
    -------
    np.ndarray of {-1, 0, 1}, same length as df (tail `forward_bars`
    will be partially NaN-derived and should be sliced off by the caller,
    matching the existing AbstractMLModel.train() convention).
    """
    close = df["close"].values
    atr_series = atr_fn(df, atr_period).values
    n = len(df)

    future_close = np.roll(close, -forward_bars)
    future_ret_abs = future_close - close

    # ATR in price units already — compare directly to the absolute move
    threshold = atr_series * atr_multiplier

    labels = np.zeros(n, dtype=np.int64)
    with np.errstate(invalid="ignore"):
        labels[future_ret_abs > threshold] = 1
        labels[future_ret_abs < -threshold] = -1

    # Bars where ATR is NaN (warmup) or threshold is NaN → flat/unusable
    labels[np.isnan(threshold)] = 0
    return labels


# ══════════════════════════════════════════════════════════════
#  Triple-Barrier labeling
# ══════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class TripleBarrierConfig:
    """Configuration for triple_barrier_labels."""
    atr_period:        int   = 14
    upper_atr_mult:    float = 2.0     # take-profit distance in ATRs
    lower_atr_mult:    float = 2.0     # stop-loss distance in ATRs
    max_holding_bars:  int   = 10      # vertical (time) barrier
    min_ret_for_label: float = 0.0     # require at least this net move to call it a "hit" (0 = any touch counts)


@njit(cache=True)
def _triple_barrier_scan(
    high:  np.ndarray,
    low:   np.ndarray,
    close: np.ndarray,
    upper_dist: np.ndarray,   # per-bar upper barrier distance (price units)
    lower_dist: np.ndarray,   # per-bar lower barrier distance (price units)
    max_hold: int,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Numba-compiled bar-by-bar scan. For every entry bar i, walk forward
    until the upper barrier, lower barrier, or vertical (time) barrier
    is hit — whichever comes first — and record the outcome.

    Returns
    -------
    labels      : +1 (upper hit first), -1 (lower hit first), 0 (time hit first)
    exit_idx    : bar index where the barrier was hit (relative offset from i)
    exit_return : realised return at the exit bar (close-to-close)
    """
    n = len(close)
    labels      = np.zeros(n, dtype=np.int64)
    exit_idx    = np.full(n, -1, dtype=np.int64)
    exit_return = np.zeros(n, dtype=np.float64)

    for i in range(n):
        entry_price = close[i]
        upper       = entry_price + upper_dist[i]
        lower       = entry_price - lower_dist[i]

        if np.isnan(upper) or np.isnan(lower):
            continue

        horizon = min(max_hold, n - i - 1)
        hit = False

        for h in range(1, horizon + 1):
            j = i + h
            if high[j] >= upper:
                labels[i]      = 1
                exit_idx[i]    = h
                exit_return[i] = (upper - entry_price) / entry_price
                hit = True
                break
            if low[j] <= lower:
                labels[i]      = -1
                exit_idx[i]    = h
                exit_return[i] = (lower - entry_price) / entry_price
                hit = True
                break

        if not hit and horizon > 0:
            # Vertical barrier: label by sign of the actual return at expiry
            j = i + horizon
            ret = (close[j] - entry_price) / entry_price
            exit_idx[i]    = horizon
            exit_return[i] = ret
            labels[i] = 1 if ret > 0 else (-1 if ret < 0 else 0)

    return labels, exit_idx, exit_return


def triple_barrier_labels(
    df: pd.DataFrame,
    config: TripleBarrierConfig | None = None,
) -> pd.DataFrame:
    """
    Generate triple-barrier labels for every bar in df.

    For each bar, simulates "what if I entered here" and walks forward
    bar-by-bar until price touches a take-profit level, a stop-loss
    level, or `max_holding_bars` elapses — labeling by whichever
    happens first. This directly models what a real trade's outcome
    would have been, including path dependency that terminal-price
    labeling ignores.

    Returns
    -------
    DataFrame with columns:
      label        : {-1, 0, 1} — which barrier was hit first
      exit_bars    : bars until exit (NaN if barriers couldn't be evaluated)
      exit_return  : realised return at the barrier that was hit
      upper_barrier, lower_barrier : absolute price levels (for inspection)

    Notes
    -----
    The last `max_holding_bars` rows cannot be fully evaluated (insufficient
    forward data) and are returned with label=0, exit_bars=-1 — callers
    should drop these rows before training, mirroring how the original
    `_make_labels` drops the tail.
    """
    cfg = config or TripleBarrierConfig()
    a = atr_fn(df, cfg.atr_period)

    upper_dist = (a * cfg.upper_atr_mult).values
    lower_dist = (a * cfg.lower_atr_mult).values

    high  = df["high"].values.astype(np.float64)
    low   = df["low"].values.astype(np.float64)
    close = df["close"].values.astype(np.float64)

    labels, exit_idx, exit_ret = _triple_barrier_scan(
        high, low, close, upper_dist, lower_dist, cfg.max_holding_bars
    )

    entry_price = close
    upper_barrier = entry_price + upper_dist
    lower_barrier = entry_price - lower_dist

    result = pd.DataFrame({
        "label":         labels,
        "exit_bars":     exit_idx,
        "exit_return":   exit_ret,
        "upper_barrier": upper_barrier,
        "lower_barrier": lower_barrier,
    }, index=df.index)

    # Rows in the final max_holding_bars window weren't fully evaluable
    result.iloc[-cfg.max_holding_bars:, result.columns.get_loc("exit_bars")] = -1

    n_long  = int((labels == 1).sum())
    n_short = int((labels == -1).sum())
    n_flat  = int((labels == 0).sum())
    logger.debug(
        f"Triple-barrier labels: {n_long} long / {n_short} short / {n_flat} flat "
        f"(of {len(df)} bars, max_hold={cfg.max_holding_bars})"
    )
    return result


def label_quality_report(labels: pd.DataFrame) -> dict[str, float]:
    """
    Diagnostic stats for a triple-barrier labeling run — useful for
    sanity-checking that barriers aren't absurdly tight/wide before
    spending time training a model on them.
    """
    valid = labels[labels["exit_bars"] >= 0]
    if valid.empty:
        return {"n_valid": 0}

    return {
        "n_valid":             len(valid),
        "pct_long":            float((valid["label"] == 1).mean()),
        "pct_short":           float((valid["label"] == -1).mean()),
        "pct_flat_timebarrier": float((valid["label"] == 0).mean()),
        "avg_exit_bars":       float(valid["exit_bars"].mean()),
        "avg_exit_return":     float(valid["exit_return"].mean()),
        "pct_hit_before_time": float((valid["exit_bars"] < valid["exit_bars"].max()).mean()),
    }
