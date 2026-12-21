"""
StrategyRouter: runs every configured strategy for one symbol and hands the
engine at most one ``Signal`` per bar.

It is a drop-in for ``SignalGenerator`` (same ``generate(df_primary, ...)``
call), so ``DecisionEngine`` needs no change: pass ``build_routers(...)`` as
``signal_generators``.

Rules:
* A strategy whose mode may not trade on this account (``shadow`` always;
  ``paper`` on a live account) only records its intents in ``shadow_log``.
  It can never cause an order.
* Tradable intents are netted: each counts ``conviction × capital_budget``
  for its direction. The side with the larger total wins if it clears
  ``min_net_conviction``; its strongest intent becomes the signal.
* The signal carries ``metadata["strategy_id"]`` so orders and fills can be
  attributed (``orders.strategy_id``, migration v3).
* One strategy raising an error is logged and skipped; the others still run.
"""

from __future__ import annotations

import dataclasses
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pandas as pd
from loguru import logger

from trading_ai.core.models import (
    MarketRegime,
    Signal,
    SignalComponent,
    SignalDirection,
    TimeFrame,
)
from trading_ai.strategies.base import Strategy, StrategyContext, StrategyMode, TargetIntent

if TYPE_CHECKING:
    from trading_ai.core.models import Position
    from trading_ai.strategies.registry import StrategyRegistry, StrategySpec


@dataclass(frozen=True)
class ShadowRecord:
    """An intent that was logged but not traded."""

    at: datetime
    bar_time: Any
    strategy_id: str
    intent: TargetIntent
    reason: str            # "shadow mode" | "paper strategy on live account" | "outvoted"


@dataclass
class _Slot:
    spec: StrategySpec
    strategy: Strategy


class StrategyRouter:
    """All strategies for one symbol."""

    def __init__(
        self,
        symbol: str,
        slots: Iterable[tuple[StrategySpec, Strategy]],
        account_mode: str = "paper",
        primary: TimeFrame = TimeFrame.D1,
        positions: Callable[[], Mapping[str, Position]] | None = None,
        min_net_conviction: float = 0.0,
        shadow_log_size: int = 1000,
        on_shadow: Callable[[ShadowRecord], None] | None = None,
    ) -> None:
        StrategyMode.PAPER.may_trade(account_mode)   # validates the value
        self.symbol = symbol
        self.account_mode = account_mode
        self.primary = primary
        self._slots = [_Slot(spec, strat) for spec, strat in slots]
        self._positions = positions
        self._min_net = min_net_conviction
        self.shadow_log: deque[ShadowRecord] = deque(maxlen=shadow_log_size)
        self._on_shadow = on_shadow

    @property
    def strategy_ids(self) -> list[str]:
        return [s.spec.id for s in self._slots]

    def strategy(self, strategy_id: str) -> Strategy:
        for s in self._slots:
            if s.spec.id == strategy_id:
                return s.strategy
        raise KeyError(strategy_id)

    def tradable(self, spec: StrategySpec) -> bool:
        return spec.mode.may_trade(self.account_mode)

    def set_mode(self, strategy_id: str, mode: StrategyMode) -> bool:
        """Change one strategy's mode while running (promotion gates). True if it changed."""
        from dataclasses import replace
        for s in self._slots:
            if s.spec.id == strategy_id and s.spec.mode is not mode:
                s.spec = replace(s.spec, mode=mode)
                return True
        return False

    # ── SignalGenerator-compatible entry point ───────────────

    def generate(
        self,
        df_primary: pd.DataFrame,
        multi_tf_bars: Mapping[TimeFrame, pd.DataFrame] | None = None,
        price: float | None = None,
    ) -> Signal | None:
        bars: dict[TimeFrame, pd.DataFrame] = dict(multi_tf_bars or {})
        bars[self.primary] = df_primary
        positions: Mapping[str, Any] = self._positions() if self._positions else {}
        bar_time = df_primary.index[-1] if len(df_primary) else None
        ctx = StrategyContext(symbol=self.symbol, bars=bars, primary=self.primary,
                              now=datetime.now(UTC), positions=positions, price=price)

        votes: list[tuple[_Slot, TargetIntent]] = []
        for slot in self._slots:
            if len(df_primary) < slot.strategy.warmup_bars:
                continue
            try:
                intents = slot.strategy.on_bars(ctx)
            except Exception as exc:   # one broken strategy must not stop the others
                logger.error(f"Strategy {slot.spec.id} failed on {self.symbol}: {exc!r}")
                continue
            for intent in intents:
                if intent.symbol != self.symbol:
                    logger.warning(f"Strategy {slot.spec.id} returned an intent for "
                                   f"{intent.symbol} while running on {self.symbol}; ignored")
                    continue
                intent = dataclasses.replace(intent, strategy_id=slot.spec.id)
                if self.tradable(slot.spec):
                    votes.append((slot, intent))
                else:
                    reason = ("shadow mode" if slot.spec.mode == StrategyMode.SHADOW
                              else f"{slot.spec.mode.value} strategy on {self.account_mode} account")
                    self._shadow(bar_time, intent, reason)

        winner = self._net(votes)
        for _slot, intent in votes:
            if winner is None or intent is not winner[1]:
                self._shadow(bar_time, intent, "outvoted")
        if winner is None:
            return None
        return self._to_signal(winner[0], winner[1], df_primary, bar_time, price)

    # ── internals ────────────────────────────────────────────

    def _net(self, votes: list[tuple[_Slot, TargetIntent]]) -> tuple[_Slot, TargetIntent] | None:
        if not votes:
            return None
        total: dict[SignalDirection, float] = {}
        for slot, intent in votes:
            total[intent.direction] = (total.get(intent.direction, 0.0)
                                       + intent.conviction * slot.spec.capital_budget)
        long_, short = total.get(SignalDirection.LONG, 0.0), total.get(SignalDirection.SHORT, 0.0)
        if SignalDirection.CLOSE in total and long_ == short == 0.0:
            side = SignalDirection.CLOSE
        elif long_ > short and long_ - short > self._min_net:
            side = SignalDirection.LONG
        elif short > long_ and short - long_ > self._min_net:
            side = SignalDirection.SHORT
        else:
            return None   # a tie or too weak: do nothing
        candidates = [(s, i) for s, i in votes if i.direction == side]
        return max(candidates, key=lambda v: v[1].conviction * v[0].spec.capital_budget)

    def _shadow(self, bar_time: Any, intent: TargetIntent, reason: str) -> None:
        rec = ShadowRecord(at=datetime.now(UTC), bar_time=bar_time,
                           strategy_id=intent.strategy_id, intent=intent, reason=reason)
        self.shadow_log.append(rec)
        logger.info(f"[shadow:{intent.strategy_id}] {intent.direction.value} {intent.symbol} "
                    f"conviction={intent.conviction:.2f} ({reason}) {intent.rationale}")
        if self._on_shadow is not None:
            try:
                self._on_shadow(rec)
            except Exception as exc:
                logger.warning(f"on_shadow hook failed: {exc!r}")

    def _to_signal(self, slot: _Slot, intent: TargetIntent, df: pd.DataFrame,
                   bar_time: Any, price: float | None) -> Signal:
        meta = {"strategy_id": slot.spec.id, "strategy_version": slot.strategy.version,
                "strategy_mode": slot.spec.mode.value,
                "capital_budget": slot.spec.capital_budget}
        if intent.source_signal is not None:
            # Legacy generator: pass its exact signal through, tagged.
            src = intent.source_signal
            return dataclasses.replace(src, metadata={**src.metadata, **meta})
        entry = float(price if price is not None else df["close"].iloc[-1])
        rr = None
        if intent.stop is not None and intent.target is not None and intent.stop != entry:
            rr = abs(intent.target - entry) / abs(entry - intent.stop)
        ts = bar_time.to_pydatetime() if isinstance(bar_time, pd.Timestamp) else datetime.now(UTC)
        return Signal(
            symbol=self.symbol,
            direction=intent.direction,
            confidence=intent.conviction,
            components=(SignalComponent(source=f"{slot.strategy.name} v{slot.strategy.version}",
                                        direction=intent.direction,
                                        confidence=intent.conviction,
                                        rationale=intent.rationale,
                                        source_key=slot.spec.id),),
            regime=MarketRegime.UNKNOWN,
            timestamp=ts,
            risk_reward=rr,
            stop_loss=intent.stop,
            take_profit=intent.target,
            entry_price=entry,
            metadata={**meta, "bar_time": bar_time, "horizon_bars": intent.horizon_bars},
        )


def build_routers(
    registry: StrategyRegistry,
    specs: Iterable[StrategySpec],
    symbols: Iterable[str],
    account_mode: str = "paper",
    primary: TimeFrame = TimeFrame.D1,
    positions: Callable[[], Mapping[str, Position]] | None = None,
    on_shadow: Callable[[ShadowRecord], None] | None = None,
) -> dict[str, StrategyRouter]:
    """One router per symbol with every enabled strategy that applies to it.

    Pass the result to ``DecisionEngine(signal_generators=...)``.
    """
    enabled = [s for s in specs if s.enabled]
    routers: dict[str, StrategyRouter] = {}
    for sym in symbols:
        slots = [(spec, registry.build(spec, sym)) for spec in enabled if spec.applies_to(sym)]
        routers[sym] = StrategyRouter(sym, slots, account_mode=account_mode, primary=primary,
                                      positions=positions, on_shadow=on_shadow)
        modes = ", ".join(f"{spec.id}={spec.mode.value}" for spec, _ in slots) or "none"
        logger.info(f"Strategies for {sym} ({account_mode} account): {modes}")
    return routers
