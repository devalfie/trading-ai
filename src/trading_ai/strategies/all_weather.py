"""
The all-weather core (docs/autonomous-appliance-spec.md 4.3): hold each of a
few unlike ETFs (equity, bond, gold, commodity) only while its own trend is up.
Money not held stays in cash, which the T-bill sweep can put to work.

The strategy only says *whether* to hold one symbol. How much is held is the
risk manager's job (per-ETF cap, loss at stop, portfolio heat, sector), so this
file cannot raise any limit.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from types import MappingProxyType
from typing import Any

from trading_ai.core.models import SignalDirection
from trading_ai.indicators.volatility import atr
from trading_ai.strategies.base import StrategyContext, TargetIntent

RULES = ("sma", "momentum", "always")   # "always" is the no-signal control for studies


@dataclass(frozen=True)
class AllWeatherParams:
    rule: str = "sma"
    period: int = 200          # average length, or momentum lookback
    skip: int = 21             # momentum only: ignore the newest bars
    exit_band: float = 0.0     # sell only this far below the trend line
    atr_period: int = 20
    stop_atr: float = 8.0      # disaster stop; the trend rule is the normal exit
    target_atr: float = 200.0  # far away: a profit target would cut the trends off
    conviction: float = 0.8

    def __post_init__(self) -> None:
        if self.rule not in RULES:
            raise ValueError(f"rule must be one of {RULES}")
        if self.period < 2 or not 0 <= self.skip < self.period:
            raise ValueError("need period >= 2 and 0 <= skip < period")
        if not 0 <= self.exit_band < 1:
            raise ValueError("exit_band must be in [0, 1)")
        if self.stop_atr <= 0 or self.target_atr < 1.5 * self.stop_atr:
            raise ValueError("need stop_atr > 0 and target_atr >= 1.5 * stop_atr")
        if not 0 < self.conviction <= 1:
            raise ValueError("conviction must be in (0, 1]")


@dataclass
class AllWeatherStrategy:
    """Long while the trend is up, ``CLOSE`` once it has turned, never short."""

    cfg: AllWeatherParams = field(default_factory=AllWeatherParams)
    name: str = "all_weather"
    version: str = "1"

    @property
    def warmup_bars(self) -> int:
        return max(self.cfg.period, self.cfg.atr_period) + 2

    @property
    def params(self) -> Mapping[str, Any]:
        return MappingProxyType(asdict(self.cfg))

    def _strength(self, close: Any) -> float:
        """Above 0: trend up. Below -exit_band: trend down."""
        if self.cfg.rule == "always":
            return 1.0
        if self.cfg.rule == "momentum":
            return float(close.iloc[-1 - self.cfg.skip] / close.iloc[-self.cfg.period] - 1)
        return float(close.iloc[-1] / close.iloc[-self.cfg.period:].mean() - 1)

    def on_bars(self, ctx: StrategyContext) -> list[TargetIntent]:
        df = ctx.df
        if len(df) < self.warmup_bars:
            return []
        strength = self._strength(df["close"])
        why = f"{self.cfg.rule} trend {strength:+.1%}"
        if strength < -self.cfg.exit_band:
            return [TargetIntent(symbol=ctx.symbol, direction=SignalDirection.CLOSE,
                                 conviction=self.cfg.conviction, rationale=why)]
        if strength <= 0:
            return []          # inside the band: keep what is held, buy nothing
        price = ctx.last_price
        a = float(atr(df, self.cfg.atr_period).iloc[-1])
        stop = price - self.cfg.stop_atr * a
        if not 0 < stop < price:
            return []
        return [TargetIntent(
            symbol=ctx.symbol, direction=SignalDirection.LONG, conviction=self.cfg.conviction,
            stop=stop, target=price + self.cfg.target_atr * a, rationale=why)]
