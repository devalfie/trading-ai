"""
A fixed share of the account in a shares-and-bond fund mix, rebalanced monthly.
Off unless ``TRADING_SLEEVE_ENABLED``; built-in paper account only.

The sleeve decides *what it would like to hold*. Every order still goes through
the engine: the risk manager's limits, the pre-trade gate, the circuit breaker,
pause and the kill switch. It cannot raise any limit, and a fund's target is
clipped to the per-position cap.

Each holding has a stop-loss ``stop_pct`` below the price, moved up (never
down) at each monthly rebalance. A fund sold by its stop or by the kill switch
is not bought back until the next month, also while another fund's order is
still being retried.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger

from trading_ai.engine.exits import MAX_QUOTE_AGE

STRATEGY_ID = "sleeve"


@dataclass(frozen=True)
class SleeveConfig:
    share: float = 0.20                      # of equity, across all the funds
    weights: Mapping[str, float] = field(default_factory=lambda: {"SPY": 0.6, "AGG": 0.4})
    stop_pct: float = 0.08
    min_trade_pct: float = 0.005             # smaller differences are left alone

    def __post_init__(self) -> None:
        if not 0 < self.share <= 1:
            raise ValueError("sleeve share must be in (0, 1]")
        if not 0 < self.stop_pct < 0.5:
            raise ValueError("sleeve stop must be between 0 and 0.5")
        if (not self.weights or any(w <= 0 for w in self.weights.values())
                or sum(self.weights.values()) > 1 + 1e-9):
            raise ValueError("sleeve weights must be positive and add up to at most 1")


class Sleeve:
    """
    Parameters
    ----------
    engine     : the DecisionEngine that owns the account
    config     : funds, share and stop distance
    state_path : JSON file remembering this month's progress (None = memory only)
    """

    def __init__(self, engine: Any, config: SleeveConfig | None = None,
                 state_path: Path | None = None) -> None:
        self.engine = engine
        self.config = config or SleeveConfig()
        self.state_path = state_path
        self.month = ""                  # "2027-01": the month the two sets are about
        self.done: set[str] = set()      # rebalanced this month: left alone until the next
        self.held: set[str] = set()      # held at a try: once gone, not bought back
        self._tried = ""         # "2027-01-04": blocked, try again another day
        self._warned: set[str] = set()
        self._load()

    def run(self, now: datetime, *,
            is_open: Callable[[str, datetime], bool],
            quotes: Callable[[list[str]], Mapping[str, Any]],
            bars: Callable[[str], Any]) -> bool:
        """Rebalance if this month's has not happened yet. True if it did now."""
        month, day = now.strftime("%Y-%m"), now.date().isoformat()
        if self.month != month:
            self.month, self.done, self.held = month, set(), set()
        if self._tried == day or self.engine.is_paused:
            return False
        funds = [s for s in self._funds() if s not in self.done]
        if not funds or not all(is_open(s, now) for s in funds):
            return False
        prices: dict[str, float] = {}
        latest = quotes(funds)
        for sym in funds:
            quote = latest.get(sym)
            if quote is None or not quote.price > 0 or abs(now - quote.at) > MAX_QUOTE_AGE:
                return False     # no fresh price for every fund: try next cycle
            prices[sym] = float(quote.price)

        engine = self.engine
        mark = getattr(engine.broker, "set_price", None)
        if mark is not None:
            for sym, price in prices.items():
                mark(sym, price)
        equity = engine.broker.get_account().equity
        if equity <= 0:
            return False
        orders: list[tuple[float, str]] = []
        for sym in funds:
            weight = min(self.config.share * self.config.weights[sym], engine.position_cap(sym))
            position = engine.broker.get_position(sym)
            held = position.quantity if position is not None else 0.0
            if held:
                self.held.add(sym)
            elif sym in self.held:       # sold since the last try: wait for next month
                self.done.add(sym)
                continue
            gap = weight * equity - held * prices[sym]
            if abs(gap) >= self.config.min_trade_pct * equity:
                orders.append((gap / prices[sym], sym))
            else:
                if held:
                    engine.raise_stop(sym, prices[sym] * (1 - self.config.stop_pct))
                self.done.add(sym)

        blocked = False
        for quantity, sym in sorted(orders):     # sales first: they free the cash
            why = engine.trade_sleeve(sym, quantity, prices[sym],
                                      prices[sym] * (1 - self.config.stop_pct), bars(sym))
            if why:
                blocked = True
                logger.warning(f"Sleeve: {sym} not rebalanced: {why}")
            if not why or why == "outcome unknown":     # an unknown order may have filled
                self.done.add(sym)
                if quantity > 0:
                    self.held.add(sym)
            self._save()
        if blocked:
            self._tried = day
        self._save()
        return not blocked

    def _funds(self) -> list[str]:
        """The sleeve's funds, leaving out any the signals also trade."""
        traded = set(self.engine.symbols)
        for sym in sorted(set(self.config.weights) & traded - self._warned):
            self._warned.add(sym)
            logger.warning(f"Sleeve: {sym} is also a signal symbol, so the sleeve leaves it alone")
        return sorted(set(self.config.weights) - traded)

    def _load(self) -> None:
        if self.state_path is None or not self.state_path.exists():
            return
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.month = str(state["month"])
            self.done = {str(s) for s in state["done"]}
            self.held = {str(s) for s in state["held"]}
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.warning(f"Sleeve: unreadable state, starting fresh: {exc}")

    def _save(self) -> None:
        if self.state_path is None:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"month": self.month, "done": sorted(self.done),
                                       "held": sorted(self.held)}), encoding="utf-8")
            tmp.replace(self.state_path)
        except OSError as exc:
            logger.warning(f"Sleeve: could not save state: {exc}")


def config_from_env(env: Mapping[str, str] | None = None) -> SleeveConfig | None:
    """The sleeve ``trading-ai run`` should use, or None when off (the default)."""
    e = os.environ if env is None else env
    if e.get("TRADING_SLEEVE_ENABLED", "").strip().lower() not in ("1", "true", "yes", "on"):
        return None
    changes: dict[str, Any] = {}
    if share := e.get("TRADING_SLEEVE_PCT", "").strip():
        changes["share"] = float(share)
    if funds := e.get("TRADING_SLEEVE_FUNDS", "").strip():
        pairs = (item.partition(":") for item in funds.split(","))
        changes["weights"] = {sym.strip().upper(): float(w) for sym, _, w in pairs}
    return SleeveConfig(**changes)
