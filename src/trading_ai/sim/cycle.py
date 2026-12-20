"""One cycle of the live trading loop, shared by live, paper and simulation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from trading_ai.core.models import Signal


@dataclass
class CycleResult:
    signals: dict[str, Signal] = field(default_factory=dict)
    errors:  dict[str, str]    = field(default_factory=dict)
    exits:   list[str]         = field(default_factory=list)
    breaker: str | None        = None


def run_cycle(engine: Any, broker: Any, frames: dict[str, pd.DataFrame]) -> CycleResult:
    """
    The body of the ``run`` loop in ``main.py``, minus I/O and printing:

    1. for each symbol: mark the broker at the last close (paper only) and call
       ``engine.on_bar`` (decide → gate → breaker → submit);
    2. ``engine.check_exits()`` on every open position;
    3. ``engine.check_risk()`` (account circuit breaker).

    Keep this in step with ``main.py`` (ideally ``main.py`` calls it) so a
    simulation exercises exactly the code that trades.
    """
    result = CycleResult()
    for sym, df in frames.items():
        if df is None or df.empty:
            continue
        try:
            if hasattr(broker, "set_price"):
                broker.set_price(sym, float(df["close"].iloc[-1]))
            signal = engine.on_bar(sym, df)
            if signal is not None:
                result.signals[sym] = signal
        except Exception as exc:  # the live loop warns and carries on
            result.errors[sym] = str(exc)
    result.exits = list(engine.check_exits())
    result.breaker = engine.check_risk()
    return result
