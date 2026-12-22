"""
trading_ai.risk.position_sizer
================================
Position sizing algorithms — determines HOW MUCH to trade.

Methods implemented:
  kelly_criterion    : Optimal fraction of capital (use fractional Kelly!)
  atr_position_size  : Risk fixed $ per trade; stops sized by ATR
  fixed_fractional   : Simple % of equity per trade
  volatility_scaled  : Inverse-volatility weighting

The RiskManager calls position_size() to determine the final quantity
after all risk limits are validated.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
from loguru import logger

from trading_ai.core.models import RiskParameters
from trading_ai.risk import policy

# The loss at the stop is sized from at most this, so raising the per-trade
# cap buys bigger positions in calm names without raising the money at risk.
MAX_RISK_BASE = 0.05

# ══════════════════════════════════════════════════════════════
#  Sizing algorithms
# ══════════════════════════════════════════════════════════════

def kelly_fraction(
    win_rate:    float,
    avg_win:     float,
    avg_loss:    float,
    kelly_mult:  float = 0.25,
) -> float:
    """
    Kelly Criterion: f* = (p*b - q) / b
    where p=win_rate, q=1-p, b=avg_win/avg_loss

    We always use fractional Kelly (default 25%) to reduce variance
    while still outperforming naive fixed-fraction strategies.

    Parameters
    ----------
    win_rate   : Historical win rate (0–1)
    avg_win    : Average winning trade PnL (positive)
    avg_loss   : Average losing trade PnL (positive, absolute value)
    kelly_mult : Fraction of Kelly to use (0.25 = quarter-Kelly)

    Returns
    -------
    float : Recommended fraction of capital to risk (0–1)
    """
    if avg_loss <= 0 or avg_win <= 0 or win_rate <= 0 or win_rate >= 1:
        return 0.01  # fallback to minimal sizing

    b = avg_win / avg_loss
    p = win_rate
    q = 1 - p

    kelly = (p * b - q) / b
    fractional = kelly * kelly_mult

    # Hard ceiling at 5% even with perfect Kelly
    return float(max(0.001, min(0.05, fractional)))


def atr_position_size(
    equity:        float,
    price:         float,
    atr_value:     float,
    risk_pct:      float  = 0.01,    # risk 1% of equity per trade
    atr_multiplier: float = 2.0,     # stop = 2*ATR from entry
    max_pct:       float  = 0.05,    # never exceed 5% of equity
) -> tuple[float, float]:
    """
    ATR-based position sizing.

    Calculates quantity such that a stop-loss at `atr_multiplier * ATR`
    from entry risks exactly `risk_pct` of equity.

    Returns
    -------
    (quantity, stop_distance)
      quantity      : shares / units to trade
      stop_distance : stop-loss distance in price units
    """
    if atr_value <= 0 or price <= 0:
        return 0.0, 0.0

    stop_distance   = atr_multiplier * atr_value
    risk_per_share  = stop_distance
    dollar_risk     = equity * risk_pct
    raw_quantity    = dollar_risk / risk_per_share
    max_quantity    = (equity * max_pct) / price
    quantity        = min(raw_quantity, max_quantity)

    logger.debug(
        f"ATR sizing: equity={equity:,.0f} risk={risk_pct:.1%} "
        f"ATR={atr_value:.4f} stop={stop_distance:.4f} qty={quantity:.2f}"
    )
    return float(quantity), float(stop_distance)


def fixed_fractional(
    equity:  float,
    price:   float,
    fraction: float = 0.02,   # 2% of equity per trade
) -> float:
    """
    Simple fixed-fractional sizing — invest `fraction` of equity per trade.

    Easiest to understand and implement; less optimal than Kelly but robust.
    """
    if price <= 0:
        return 0.0
    return float((equity * fraction) / price)


def volatility_scaled_size(
    equity:       float,
    price:        float,
    daily_vol_pct: float,            # annualised vol as decimal (e.g. 0.20 for 20%)
    target_vol:   float = 0.01,      # target 1% daily portfolio vol from this position
    max_pct:      float = 0.10,      # max 10% of equity
) -> float:
    """
    Inverse-volatility position sizing — higher-vol assets get smaller positions.

    Size = (target_vol / asset_daily_vol) * equity / price

    Parameters
    ----------
    daily_vol_pct  : Asset daily volatility (annualised / sqrt(252))
    target_vol     : Target daily vol contribution from this position
    """
    daily_vol = daily_vol_pct / np.sqrt(252)
    if daily_vol <= 0 or price <= 0:
        return 0.0

    fraction = min(target_vol / daily_vol, max_pct)
    quantity = (equity * fraction) / price
    return float(max(0, quantity))


# ══════════════════════════════════════════════════════════════
#  Unified PositionSizer
# ══════════════════════════════════════════════════════════════

class PositionSizer:
    """
    Unified position sizer that delegates to the appropriate algorithm
    based on available data and risk parameters.

    Priority:
      1. ATR sizing (best — uses market volatility)
      2. Kelly sizing (if historical stats available)
      3. Fixed fractional (fallback)
    """

    def __init__(self, params: RiskParameters | None = None) -> None:
        self.params = policy.clamp_params(params or RiskParameters())

    def calculate(
        self,
        equity:        float,
        price:         float,
        df:            pd.DataFrame | None = None,   # for ATR computation
        win_rate:      float | None = None,           # for Kelly
        avg_win:       float | None = None,
        avg_loss:      float | None = None,
        confidence:    float = 0.5,                  # signal confidence
        max_position_pct: float | None = None,       # per-symbol cap (ETFs)
    ) -> dict[str, Any]:
        """
        Calculate position size using the best available method.

        Returns dict with:
          quantity      : recommended shares to trade
          stop_loss_dist: stop distance in price units
          method        : sizing method used
          fraction      : capital fraction allocated

        Whatever the method, a hit stop never loses more than
        ``policy.MAX_LOSS_AT_STOP`` of equity.
        """
        sizing = self._size(equity, price, df, win_rate, avg_win, avg_loss, confidence,
                            self.params.max_position_size_pct if max_position_pct is None
                            else max_position_pct)
        distance = sizing["stop_loss_dist"]
        if distance > 0 and equity > 0:
            most = equity * policy.MAX_LOSS_AT_STOP / distance
            if sizing["quantity"] > most:
                sizing["quantity"] = most
                sizing["fraction"] = most * price / equity
        return sizing

    def _size(
        self,
        equity: float,
        price: float,
        df: pd.DataFrame | None,
        win_rate: float | None,
        avg_win: float | None,
        avg_loss: float | None,
        confidence: float,
        max_position_pct: float,
    ) -> dict[str, Any]:

        # ── Method 1: ATR sizing ─────────────────────────────
        if df is not None and len(df) > 15:
            try:
                from trading_ai.indicators.volatility import atr as atr_fn
                atr_val = float(atr_fn(df, 14).iloc[-1])
                if atr_val > 0:
                    qty, stop_dist = atr_position_size(
                        equity         = equity,
                        price          = price,
                        atr_value      = atr_val,
                        risk_pct       = min(max_position_pct, MAX_RISK_BASE) * 0.5 * confidence,
                        atr_multiplier = self.params.default_atr_multiplier,
                        max_pct        = max_position_pct,
                    )
                    fraction = qty * price / equity if equity > 0 else 0
                    return {
                        "quantity":       qty,
                        "stop_loss_dist": stop_dist,
                        "method":         "atr",
                        "fraction":       fraction,
                    }
            except Exception as exc:
                logger.debug(f"ATR sizing failed: {exc}")

        # ── Method 2: Kelly ──────────────────────────────────
        if win_rate is not None and avg_win is not None and avg_loss is not None:
            try:
                kelly_f = kelly_fraction(
                    win_rate, avg_win, avg_loss,
                    kelly_mult=self.params.kelly_fraction,
                ) * confidence

                kelly_f = min(kelly_f, max_position_pct)
                qty     = (equity * kelly_f) / price if price > 0 else 0
                return {
                    "quantity":       qty,
                    "stop_loss_dist": price * 0.02,    # default 2% stop
                    "method":         "kelly",
                    "fraction":       kelly_f,
                }
            except Exception as exc:
                logger.debug(f"Kelly sizing failed: {exc}")

        # ── Method 3: Fixed fractional (fallback) ────────────
        fraction = max_position_pct * 0.5 * confidence
        qty      = fixed_fractional(equity, price, fraction)
        return {
            "quantity":       qty,
            "stop_loss_dist": price * 0.02,
            "method":         "fixed_fractional",
            "fraction":       fraction,
        }
