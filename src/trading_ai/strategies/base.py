"""
Core types of the strategy framework.

A *strategy* is a pure function of market data: it looks at bars (and a
read-only view of current positions) and says what it would like to hold.
It never talks to a broker. Sizing, risk checks, the kill switch and order
submission all stay in the engine, above every strategy.

The protocol is deliberately small (five members) so that adding a new
strategy is a single class with one method.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from trading_ai.core.models import SignalDirection, TimeFrame

if TYPE_CHECKING:
    import pandas as pd

    from trading_ai.core.models import Position, Signal


class StrategyMode(str, Enum):
    """How far a strategy is trusted.

    ``shadow``: runs and logs what it would do, never trades.
    ``paper``:  trades in paper accounts only (shadowed on a live account).
    ``live``:   trades in paper and live accounts.
    """

    SHADOW = "shadow"
    PAPER = "paper"
    LIVE = "live"

    @property
    def rank(self) -> int:
        return {"shadow": 0, "paper": 1, "live": 2}[self.value]

    def may_trade(self, account_mode: str) -> bool:
        """True when a strategy in this mode may place orders on an account
        running in ``account_mode`` ("paper" or "live")."""
        if account_mode not in ("paper", "live"):
            raise ValueError(f"account_mode must be 'paper' or 'live', not {account_mode!r}")
        return self.rank >= StrategyMode(account_mode).rank


@dataclass(frozen=True, slots=True)
class TargetIntent:
    """What a strategy would like to do with one symbol, right now.

    ``conviction`` is 0-1. ``stop`` / ``target`` are absolute prices.
    ``source_signal`` lets an adapter around the legacy ``SignalGenerator``
    hand its exact ``Signal`` through unchanged.
    """

    symbol: str
    direction: SignalDirection
    conviction: float
    stop: float | None = None
    target: float | None = None
    horizon_bars: int | None = None
    rationale: str = ""
    strategy_id: str = ""
    source_signal: Signal | None = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        if not 0.0 <= self.conviction <= 1.0:
            raise ValueError(f"conviction must be in [0, 1], got {self.conviction}")
        if self.direction == SignalDirection.NEUTRAL:
            raise ValueError("a NEUTRAL intent means 'no intent': return nothing instead")


@dataclass(frozen=True)
class StrategyContext:
    """Everything a strategy may look at for one decision.

    ``bars`` maps timeframe → OHLCV DataFrame (oldest first, last row is the
    latest closed bar). ``positions`` is read-only.
    """

    symbol: str
    bars: Mapping[TimeFrame, pd.DataFrame]
    primary: TimeFrame
    now: datetime
    positions: Mapping[str, Position] = field(default_factory=lambda: MappingProxyType({}))
    price: float | None = None

    @property
    def df(self) -> pd.DataFrame:
        """Bars of the primary timeframe."""
        return self.bars[self.primary]

    @property
    def last_price(self) -> float:
        return float(self.price if self.price is not None else self.df["close"].iloc[-1])


@runtime_checkable
class Strategy(Protocol):
    """The five members every strategy has."""

    name: str
    version: str

    @property
    def warmup_bars(self) -> int:
        """Bars needed before ``on_bars`` can say anything (attribute or property)."""
        ...

    @property
    def params(self) -> Mapping[str, Any]:
        """The parameters this instance runs with (for logs and attribution)."""
        ...

    def on_bars(self, ctx: StrategyContext) -> list[TargetIntent]:
        """Return zero or more intents. Must not mutate ``ctx``."""
        ...
