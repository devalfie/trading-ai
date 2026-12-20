"""
trading_ai.engine.activity
==========================
A short, human-readable feed of what the engine has been doing — signals,
orders, blocked orders, pauses, circuit-breaker trips — for the phone's
activity screen. Kept in memory (last ``maxlen`` entries).
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from trading_ai.core.events import (
    AnyEvent,
    ErrorEvent,
    EventBus,
    OrderEvent,
    RiskBreachEvent,
    SignalEvent,
)

Level = Literal["info", "warning", "critical"]


@dataclass(frozen=True)
class Activity:
    id: int
    at: datetime
    kind: str          # signal | order | blocked | pause | resume | kill | breaker | reconciliation | funding | exit | error
    level: Level
    message: str
    symbol: str | None = None
    data: dict[str, Any] = field(default_factory=dict)


class ActivityLog:
    def __init__(self, maxlen: int = 300) -> None:
        self._items: deque[Activity] = deque(maxlen=maxlen)
        self._last_id = 0
        self._lock = threading.Lock()

    def _next_id(self) -> int:
        # Millisecond-based and strictly increasing, so ids keep growing across
        # restarts and the phone's ?after_id= polling never misses new entries.
        self._last_id = max(self._last_id + 1, time.time_ns() // 1_000_000)
        return self._last_id

    def record(self, kind: str, message: str, level: Level = "info",
               symbol: str | None = None, **data: Any) -> Activity:
        with self._lock:
            item = Activity(self._next_id(), datetime.now(UTC), kind, level,
                            message, symbol, data)
            self._items.append(item)
        return item

    def recent(self, limit: int = 50, after_id: int | None = None) -> list[Activity]:
        """Newest first. ``after_id`` returns only entries newer than that id (for polling)."""
        with self._lock:
            items = list(self._items)
        if after_id is not None:
            items = [i for i in items if i.id > after_id]
        return items[::-1][:limit]

    # ── event bus wiring ────────────────────────────────────

    def attach(self, bus: EventBus) -> None:
        bus.register(SignalEvent, self._on_event)
        bus.register(OrderEvent, self._on_event)
        bus.register(RiskBreachEvent, self._on_event)
        bus.register(ErrorEvent, self._on_event)

    def _on_event(self, event: AnyEvent) -> None:
        if isinstance(event, SignalEvent) and event.signal is not None:
            s = event.signal
            self.record("signal", f"{s.direction.value.upper()} signal on {s.symbol} "
                        f"({s.confidence:.0%} confidence)", symbol=s.symbol,
                        direction=s.direction.value, confidence=s.confidence)
        elif isinstance(event, OrderEvent) and event.order is not None:
            o = event.order
            price = f" @ {o.filled_price:,.2f}" if o.filled_price else ""
            self.record("order", f"{o.side.value.upper()} {o.quantity:g} {o.symbol}{price} "
                        f"— {o.status.value}", symbol=o.symbol, side=o.side.value,
                        quantity=o.quantity, status=o.status.value, order_id=o.order_id)
        elif isinstance(event, RiskBreachEvent):
            self.record("breaker", event.message or event.breach_type, level="warning",
                        breach=event.breach_type)
        elif isinstance(event, ErrorEvent):
            self.record("error", f"{event.source}: {event.message}", level="warning")
