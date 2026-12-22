"""
Three plain reference strategies.

They are controls, not money makers: if the composite signal cannot beat a
moving-average cross, an RSI fade and a long-term average filter net of costs,
the composite needs work. All are stateless pure functions of the bars they are given.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from types import MappingProxyType
from typing import Any

from trading_ai.core.models import SignalDirection
from trading_ai.indicators.momentum import rsi
from trading_ai.indicators.trend import sma
from trading_ai.indicators.volatility import atr
from trading_ai.strategies.base import StrategyContext, TargetIntent


def _exits(direction: SignalDirection, price: float, atr_value: float,
           stop_atr: float, target_atr: float) -> tuple[float, float]:
    sign = 1.0 if direction == SignalDirection.LONG else -1.0
    return price - sign * stop_atr * atr_value, price + sign * target_atr * atr_value


# ── Trend following: moving-average cross ───────────────────────

@dataclass(frozen=True)
class MACrossParams:
    fast: int = 20
    slow: int = 50
    atr_period: int = 14
    stop_atr: float = 2.0
    target_atr: float = 4.0
    allow_short: bool = False

    def __post_init__(self) -> None:
        if not 1 <= self.fast < self.slow:
            raise ValueError(f"need 1 <= fast < slow, got fast={self.fast} slow={self.slow}")
        if self.stop_atr <= 0 or self.target_atr <= 0:
            raise ValueError("stop_atr and target_atr must be positive")


@dataclass
class MACrossStrategy:
    """Go long when the fast SMA crosses above the slow SMA (short on the
    cross below if allowed). Fires only on the bar of the cross."""

    cfg: MACrossParams = field(default_factory=MACrossParams)
    name: str = "ma_cross"
    version: str = "1"

    @property
    def warmup_bars(self) -> int:
        return max(self.cfg.slow, self.cfg.atr_period) + 2

    @property
    def params(self) -> Mapping[str, Any]:
        return MappingProxyType(asdict(self.cfg))

    def on_bars(self, ctx: StrategyContext) -> list[TargetIntent]:
        df = ctx.df
        if len(df) < self.warmup_bars:
            return []
        fast, slow = sma(df, self.cfg.fast), sma(df, self.cfg.slow)
        diff_now = float(fast.iloc[-1] - slow.iloc[-1])
        diff_prev = float(fast.iloc[-2] - slow.iloc[-2])
        if diff_prev <= 0 < diff_now:
            direction = SignalDirection.LONG
        elif diff_prev >= 0 > diff_now and self.cfg.allow_short:
            direction = SignalDirection.SHORT
        else:
            return []
        price = ctx.last_price
        a = float(atr(df, self.cfg.atr_period).iloc[-1])
        # Conviction grows with the gap between the averages, in ATRs.
        conviction = min(1.0, 0.5 + abs(diff_now) / max(a, 1e-12) / 2.0)
        stop, target = _exits(direction, price, a, self.cfg.stop_atr, self.cfg.target_atr)
        return [TargetIntent(
            symbol=ctx.symbol, direction=direction, conviction=conviction,
            stop=stop, target=target,
            rationale=f"SMA{self.cfg.fast} crossed {'above' if diff_now > 0 else 'below'} "
                      f"SMA{self.cfg.slow}",
        )]


# ── Mean reversion: RSI fade ────────────────────────────────────

@dataclass(frozen=True)
class RSIReversionParams:
    period: int = 14
    oversold: float = 30.0
    overbought: float = 70.0
    atr_period: int = 14
    stop_atr: float = 1.5
    target_atr: float = 2.0
    horizon_bars: int = 10
    allow_short: bool = False

    def __post_init__(self) -> None:
        if not 0 < self.oversold < self.overbought < 100:
            raise ValueError("need 0 < oversold < overbought < 100")
        if self.period < 2:
            raise ValueError("period must be >= 2")
        if self.stop_atr <= 0 or self.target_atr <= 0:
            raise ValueError("stop_atr and target_atr must be positive")


@dataclass
class RSIReversionStrategy:
    """Buy when RSI crosses back up through ``oversold`` (sell short when it
    crosses back down through ``overbought``, if allowed)."""

    cfg: RSIReversionParams = field(default_factory=RSIReversionParams)
    name: str = "rsi_reversion"
    version: str = "1"

    @property
    def warmup_bars(self) -> int:
        return max(self.cfg.period, self.cfg.atr_period) * 3   # Wilder smoothing settles

    @property
    def params(self) -> Mapping[str, Any]:
        return MappingProxyType(asdict(self.cfg))

    def on_bars(self, ctx: StrategyContext) -> list[TargetIntent]:
        df = ctx.df
        if len(df) < self.warmup_bars:
            return []
        r = rsi(df, self.cfg.period)
        now, prev = float(r.iloc[-1]), float(r.iloc[-2])
        if prev < self.cfg.oversold <= now:
            direction = SignalDirection.LONG
            depth = (self.cfg.oversold - min(prev, now)) / self.cfg.oversold
        elif prev > self.cfg.overbought >= now and self.cfg.allow_short:
            direction = SignalDirection.SHORT
            depth = (max(prev, now) - self.cfg.overbought) / (100 - self.cfg.overbought)
        else:
            return []
        price = ctx.last_price
        a = float(atr(df, self.cfg.atr_period).iloc[-1])
        stop, target = _exits(direction, price, a, self.cfg.stop_atr, self.cfg.target_atr)
        return [TargetIntent(
            symbol=ctx.symbol, direction=direction,
            conviction=min(1.0, 0.5 + max(depth, 0.0)),
            stop=stop, target=target, horizon_bars=self.cfg.horizon_bars,
            rationale=f"RSI{self.cfg.period} {prev:.1f} → {now:.1f}",
        )]


# ── Long-term average filter ────────────────────────────────────

@dataclass(frozen=True)
class SMATrendParams:
    period: int = 200
    conviction: float = 0.8      # fixed: the signal is only "above" or "not above"
    atr_period: int = 20
    stop_atr: float = 4.0

    def __post_init__(self) -> None:
        if self.period < 2:
            raise ValueError("period must be >= 2")
        if not 0 < self.conviction <= 1:
            raise ValueError("conviction must be in (0, 1]")
        if self.stop_atr <= 0:
            raise ValueError("stop_atr must be positive")


@dataclass
class SMATrendStrategy:
    """Long on every bar that closes above its long-term average, else no opinion.
    It never shorts. Mostly this is a way to own shares outside of long falls, so
    judge it against always holding, not against zero."""

    cfg: SMATrendParams = field(default_factory=SMATrendParams)
    name: str = "sma_trend"
    version: str = "1"

    @property
    def warmup_bars(self) -> int:
        return max(self.cfg.period, self.cfg.atr_period) + 2

    @property
    def params(self) -> Mapping[str, Any]:
        return MappingProxyType(asdict(self.cfg))

    def on_bars(self, ctx: StrategyContext) -> list[TargetIntent]:
        df = ctx.df
        if len(df) < self.warmup_bars:
            return []
        price = ctx.last_price
        average = float(df["close"].iloc[-self.cfg.period:].mean())
        if price <= average:
            return []
        a = float(atr(df, self.cfg.atr_period).iloc[-1])
        return [TargetIntent(
            symbol=ctx.symbol, direction=SignalDirection.LONG, conviction=self.cfg.conviction,
            stop=price - self.cfg.stop_atr * a,
            rationale=f"{price / average - 1:+.1%} above the {self.cfg.period}-bar average",
        )]
