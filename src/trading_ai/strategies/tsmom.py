"""
Time-series momentum (trend following) as a standalone strategy.

Go long when the instrument's own 12-1 month return is positive, short (if
allowed) when negative; exit/flip when the sign changes. One of the most
replicated return anomalies across equities, bonds, FX and commodities
(Moskowitz, Ooi & Pedersen 2012; Hurst, Ooi & Pedersen 2017). Its edge is
mostly in crises and long trends, so expect long flat or losing stretches.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from types import MappingProxyType
from typing import Any

import numpy as np

from trading_ai.core.models import SignalDirection
from trading_ai.indicators.volatility import atr
from trading_ai.strategies.base import StrategyContext, TargetIntent


@dataclass(frozen=True)
class TSMOMParams:
    lookback: int = 252
    skip: int = 21
    min_z: float = 0.25          # ignore weak trends (|return| < min_z sigmas)
    atr_period: int = 20
    stop_atr: float = 4.0        # wide: trend following needs room
    allow_short: bool = False

    def __post_init__(self) -> None:
        if not 0 <= self.skip < self.lookback:
            raise ValueError("need 0 <= skip < lookback")
        if self.stop_atr <= 0 or self.min_z < 0:
            raise ValueError("stop_atr must be > 0 and min_z >= 0")


@dataclass
class TSMOMStrategy:
    """Emits the current trend direction every bar; the backtester holds
    the position while the direction persists and flips on a change."""

    cfg: TSMOMParams = field(default_factory=TSMOMParams)
    name: str = "tsmom"
    version: str = "1"

    @property
    def warmup_bars(self) -> int:
        return self.cfg.lookback + 2

    @property
    def params(self) -> Mapping[str, Any]:
        return MappingProxyType(asdict(self.cfg))

    def on_bars(self, ctx: StrategyContext) -> list[TargetIntent]:
        df = ctx.df
        if len(df) < self.warmup_bars:
            return []
        close = df["close"]
        lb, skip = self.cfg.lookback, self.cfg.skip
        ret = float(close.iloc[-1 - skip] / close.iloc[-1 - lb] - 1)
        vol = float(np.log(close).diff().tail(lb).std())
        if not np.isfinite(vol) or vol <= 0:
            return []
        z = ret / (vol * np.sqrt(lb - skip))
        if abs(z) < self.cfg.min_z:
            return []
        direction = SignalDirection.LONG if z > 0 else SignalDirection.SHORT
        if direction == SignalDirection.SHORT and not self.cfg.allow_short:
            return []
        price = ctx.last_price
        a = float(atr(df, self.cfg.atr_period).iloc[-1])
        sign = 1.0 if direction == SignalDirection.LONG else -1.0
        return [TargetIntent(
            symbol=ctx.symbol, direction=direction,
            conviction=float(min(1.0, abs(np.tanh(z)))),
            stop=price - sign * self.cfg.stop_atr * a,
            rationale=f"12-1 momentum z={z:+.2f}",
        )]
