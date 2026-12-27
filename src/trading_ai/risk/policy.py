"""
trading_ai.risk.policy
======================
The risk envelope: the hard ceilings of docs/autonomous-appliance-spec.md 4.1.

They are constants in code on purpose. Config files, environment variables, the
phone, the research engine and any AI may choose values *inside* them; every
such value goes through :func:`clamp`, so asking for more gets the ceiling.
Changing a ceiling means changing this file, in a reviewed pull request.

Where each one is enforced:

=====================  ==========================  =============================
Limit                  RiskManager (sizes down)    PreTradeGate (blocks)
=====================  ==========================  =============================
Position weight        yes                         yes
Loss at stop           yes                         yes
Portfolio heat         yes                         no (needs every stop)
Sector                 yes                         yes
Gross / no margin      yes                         yes
Share of daily volume  yes                         no (needs price history)
=====================  ==========================  =============================
"""

from __future__ import annotations

import math
from dataclasses import replace
from functools import lru_cache
from typing import Final

import pandas as pd
from loguru import logger

from trading_ai.core.models import RiskParameters

# ── Position size, as a share of equity ──────────────────────
MAX_STOCK_WEIGHT: Final = 0.10
MAX_BROAD_ETF_WEIGHT: Final = 0.30

# ── Money at risk ────────────────────────────────────────────
MAX_LOSS_AT_STOP: Final = 0.01       # one position, share of equity
MAX_PORTFOLIO_HEAT: Final = 0.06     # all stops together
# Assumed distance to the stop for a position whose stop is not known.
UNKNOWN_STOP_DISTANCE: Final = 0.10

# ── Concentration, leverage, liquidity ───────────────────────
MAX_GROSS_EXPOSURE: Final = 1.0      # no margin
MAX_SECTOR_WEIGHT: Final = 0.30
MAX_ADV_PARTICIPATION: Final = 0.01  # order value / average daily dollar volume
ADV_DAYS: Final = 20
MIN_ADV_DAYS: Final = 1              # no volume at all: liquidity unknown

# ── Loss stops (fixed) ───────────────────────────────────────
MAX_DAILY_LOSS: Final = 0.02         # RiskManager: no new entries
MAX_WEEKLY_LOSS: Final = 0.05
MAX_BREAKER_DAILY_LOSS: Final = 0.03  # CircuitBreaker: pause
MAX_DRAWDOWN: Final = 0.10
# Resume re-bases the drawdown stop above, but never past this far below the
# account's highest equity: there, new entries stay blocked.
MAX_DRAWDOWN_FROM_HIGH: Final = 0.20

# Symbols are listed here, not in config, because membership raises a ceiling.
BROAD_ETFS: Final = frozenset({
    "SPY", "VOO", "IVV", "VTI", "VT", "QQQ", "IWM", "DIA",   # US / world equity
    "VEA", "VWO", "EFA", "EEM", "VXUS",                      # international equity
    "AGG", "BND", "TLT", "IEF", "SHY",                       # bonds
})
CASH_SWEEP_ETFS: Final = frozenset({"SGOV", "TBIL", "BIL", "SHV"})  # T-bill ETFs


def is_cash_sweep(symbol: str) -> bool:
    """T-bill ETFs are treated as cash: no size, stop, heat or sector limit."""
    return symbol.upper() in CASH_SWEEP_ETFS


def weight_ceiling(symbol: str) -> float:
    """Largest share of equity one position in ``symbol`` may ever be."""
    if is_cash_sweep(symbol):
        return MAX_GROSS_EXPOSURE
    return MAX_BROAD_ETF_WEIGHT if symbol.upper() in BROAD_ETFS else MAX_STOCK_WEIGHT


def clamp(name: str, value: float, ceiling: float) -> float:
    """``value``, but never above ``ceiling``. NaN and infinity are refused."""
    if not math.isfinite(value):
        # NaN compares False with everything, so it would silently disable a limit.
        raise ValueError(f"{name} must be a finite number, got {value}")
    if value > ceiling:
        logger.warning(f"{name}={value:g} is above the hard ceiling; using {ceiling:g}")
        return ceiling
    return value


# Money and prices are floats, so a loss of exactly 2% can compute as
# 0.019999999999999997. A limit that has been reached must count as reached.
_ROUNDING = 1e-9


def reached(value: float, limit: float) -> bool:
    """``value >= limit``, with rounding going to the side that stops trading."""
    return value >= limit - _ROUNDING


def stop_crossed(long: bool, price: float, stop: float) -> bool:
    """Whether ``price`` is at or through a protective stop (rounding sells)."""
    slack = abs(stop) * 1e-12
    return price <= stop + slack if long else price >= stop - slack


def clamp_params(params: RiskParameters) -> RiskParameters:
    """RiskParameters with every value brought inside the envelope."""
    ceilings = {
        "max_daily_loss_pct": MAX_DAILY_LOSS,
        "max_weekly_loss_pct": MAX_WEEKLY_LOSS,
        "max_position_size_pct": MAX_STOCK_WEIGHT,
        "max_portfolio_exposure": MAX_GROSS_EXPOSURE,
        "max_leverage": MAX_GROSS_EXPOSURE,
    }
    changes = {}
    for name, ceiling in ceilings.items():
        value = getattr(params, name)
        clamped = clamp(name, value, ceiling)
        if clamped != value:
            changes[name] = clamped
    return replace(params, **changes) if changes else params  # type: ignore[arg-type]


@lru_cache(maxsize=1)
def _sector_map() -> dict[str, str]:
    # The shipped file only: an override file must not be able to remove the cap.
    # Imported late because trading_ai.portfolio imports trading_ai.risk.
    from trading_ai.portfolio.constraints import SectorMap

    return dict(SectorMap.load().sectors)


def sector_of(symbol: str) -> str | None:
    """
    The bucket ``symbol`` counts against for the sector ceiling, or None if it
    has none (broad ETFs and T-bill ETFs are limited per symbol instead).
    Stocks missing from config/sectors.yaml share one "unknown" bucket, so a
    market-wide scan cannot fill the book with one unmapped industry.
    """
    symbol = symbol.upper()
    if symbol in BROAD_ETFS or symbol in CASH_SWEEP_ETFS:
        return None
    return _sector_map().get(symbol, "unknown")


def average_dollar_volume(df: pd.DataFrame | None) -> float | None:
    """
    Mean daily close x volume over the last :data:`ADV_DAYS` days, or None when
    that can't be known (no volume, or under :data:`MIN_ADV_DAYS` days).
    Intraday bars are added up into days first.
    """
    if df is None or "close" not in df.columns or "volume" not in df.columns:
        return None
    value = (df["close"] * df["volume"]).dropna()
    if isinstance(value.index, pd.DatetimeIndex):
        value = value.groupby(value.index.date).sum()
    value = value.tail(ADV_DAYS)
    if len(value) < MIN_ADV_DAYS:
        return None
    adv = float(value.mean())
    return adv if math.isfinite(adv) and adv > 0 else None
