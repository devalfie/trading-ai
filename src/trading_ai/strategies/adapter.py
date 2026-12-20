"""
Run any framework ``Strategy`` through the backtester and research harness.

The ``Backtester`` drives objects with ``generate(df_primary) -> Signal | None``
(the ``SignalGenerator`` interface). ``StrategySignalAdapter`` wraps a strategy
so every strategy kind can be scored with exactly the same costed,
next-bar-fill simulation — apples to apples.
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from trading_ai.core.models import MarketRegime, Signal, TimeFrame
from trading_ai.strategies.base import Strategy, StrategyContext


class StrategySignalAdapter:
    """``SignalGenerator``-compatible wrapper around a ``Strategy``."""

    def __init__(self, strategy: Strategy, symbol: str,
                 timeframe: TimeFrame = TimeFrame.D1) -> None:
        self.strategy = strategy
        self.symbol = symbol
        self.timeframe = timeframe
        # Walk-forward re-trains `_ensemble` when present; strategies with ML expose it.
        gen = getattr(strategy, "generator", None)
        self._ensemble: Any = getattr(gen, "_ensemble", None)

    def generate(self, df_primary: pd.DataFrame, multi_tf_bars: Any = None,
                 price: float | None = None) -> Signal | None:
        if len(df_primary) < self.strategy.warmup_bars:
            return None
        ts = df_primary.index[-1]
        ctx = StrategyContext(symbol=self.symbol, bars={self.timeframe: df_primary},
                              primary=self.timeframe, now=ts.to_pydatetime(), price=price)
        intents = self.strategy.on_bars(ctx)
        if not intents:
            return None
        it = intents[0]
        if it.source_signal is not None:
            return it.source_signal
        entry = float(price if price is not None else df_primary["close"].iloc[-1])
        rr = None
        if it.stop is not None and it.target is not None and entry != it.stop:
            rr = abs(it.target - entry) / abs(entry - it.stop)
        return Signal(
            symbol=self.symbol, direction=it.direction, confidence=it.conviction,
            components=(), regime=MarketRegime.UNKNOWN, timestamp=ts.to_pydatetime(),
            entry_price=entry, stop_loss=it.stop, take_profit=it.target, risk_reward=rr,
            metadata={"strategy_id": it.strategy_id or self.strategy.name,
                      "rationale": it.rationale},
        )
