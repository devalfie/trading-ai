"""
trading_ai.api.safety_view
==========================
What the phone is told about two safety rails: the fixed floor below the account's
high, and which positions have a stop resting at the broker. Read only.

Both need a broker call, and the phone polls, so answers are cached briefly.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

from loguru import logger

from trading_ai.brokers.alpaca import STOP_PREFIX
from trading_ai.core.models import OrderSide
from trading_ai.risk import policy

CACHE_SECONDS = 60.0


class SafetyView:
    def __init__(self, engine: Any, clock: Callable[[], float] = time.monotonic) -> None:
        self._engine = engine
        self._clock = clock
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, Any]] = {}

    def _cached(self, key: str, fetch: Callable[[], Any], unknown: Any) -> Any:
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None and self._clock() - hit[0] < CACHE_SECONDS:
                return hit[1]
        try:
            value = fetch()
        except Exception as exc:  # never break /status or /positions over an extra field
            logger.warning(f"API: could not read {key}: {exc}")
            value = unknown
        with self._lock:
            self._cache[key] = (self._clock(), value)
        return value

    def drawdown_from_high(self) -> float | None:
        """How far equity is below its highest ever, or None when unknown."""

        def fetch() -> float | None:
            equity = self._engine.broker.get_account().equity
            # The tracker has no public accessor; the floor test fails if it is renamed.
            tracker = self._engine._portfolio
            if equity <= 0 or not tracker.high_equity:  # no usable reading, not a total loss
                return None
            return float(tracker.drawdown_from_high(equity))

        value: float | None = self._cached("drawdown", fetch, None)
        return value

    @staticmethod
    def floor_blocks(drawdown: float | None) -> bool:
        return drawdown is not None and drawdown >= policy.MAX_DRAWDOWN_FROM_HIGH

    def broker_stop_symbols(self) -> set[str]:
        """Symbols with one of our stop orders open at the broker (empty if unknown)."""

        def fetch() -> set[str]:
            broker = self._engine.broker
            if not hasattr(broker, "sync_protective_stops"):
                return set()
            return {o.symbol for o in broker.get_open_orders()
                    if o.side == OrderSide.SELL and (o.client_id or "").startswith(STOP_PREFIX)}

        value: set[str] = self._cached("broker stops", fetch, set())
        return value
