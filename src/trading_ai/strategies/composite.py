"""
Adapter that turns today's ``SignalGenerator`` into a ``Strategy``.

The generator itself is not changed. The adapter keeps the exact ``Signal``
it produced on the intent, so the engine sees the same signal it would have
seen without the framework (only ``metadata`` gains the strategy id).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields
from types import MappingProxyType
from typing import Any

from trading_ai.engine.signal_generator import GeneratorConfig, SignalGenerator
from trading_ai.strategies.base import StrategyContext, TargetIntent

# GeneratorConfig fields a YAML file may set (``weights`` and the regime exit
# table are nested structures; they are allowed too but validated loosely).
COMPOSITE_PARAMS = frozenset(f.name for f in fields(GeneratorConfig))


@dataclass
class CompositeSignalStrategy:
    """The composite multi-source signal (trend, momentum, volume, ML, ...)."""

    generator: SignalGenerator
    name: str = "composite"
    version: str = "1"
    warmup_bars: int = 50   # SignalGenerator.generate refuses fewer bars

    @property
    def params(self) -> Mapping[str, Any]:
        cfg = self.generator.config
        return MappingProxyType({n: getattr(cfg, n) for n in sorted(COMPOSITE_PARAMS)})

    def on_bars(self, ctx: StrategyContext) -> list[TargetIntent]:
        multi = {tf: df for tf, df in ctx.bars.items() if tf != ctx.primary} or None
        signal = self.generator.generate(df_primary=ctx.df, multi_tf_bars=multi, price=ctx.price)
        if signal is None or not signal.is_actionable:
            return []
        return [TargetIntent(
            symbol=signal.symbol,
            direction=signal.direction,
            conviction=min(max(float(signal.confidence), 0.0), 1.0),
            stop=signal.stop_loss,
            target=signal.take_profit,
            rationale=f"composite score, regime {signal.regime.value}",
            source_signal=signal,
        )]


def composite_factory(
    ml_ensemble: Any | None = None,
    sentiment_analyser: Any | None = None,
) -> Callable[[str, Mapping[str, Any]], CompositeSignalStrategy]:
    """Factory used by the registry; ML and sentiment are injected by the caller
    (they are runtime objects, not YAML)."""

    def build(symbol: str, params: Mapping[str, Any]) -> CompositeSignalStrategy:
        config = GeneratorConfig(**dict(params))
        gen = SignalGenerator(symbol, ml_ensemble=ml_ensemble,
                              sentiment_analyser=sentiment_analyser, config=config)
        return CompositeSignalStrategy(generator=gen)

    return build
