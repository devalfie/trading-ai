"""
trading_ai.engine.activity
==========================
A short, human-readable feed of what the engine has been doing — signals,
orders, blocked orders, pauses, circuit-breaker trips — for the phone's
activity screen. The last ``maxlen`` entries stay in memory; with an
``EventStore`` attached (``attach_store``) every entry is also written to the
database, hash-chained, so history survives restarts.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from loguru import logger

from trading_ai.core.events import (
    AnyEvent,
    ErrorEvent,
    EventBus,
    OrderEvent,
    RiskBreachEvent,
    SignalEvent,
)

if TYPE_CHECKING:
    from trading_ai.storage.events import EventStore

Level = Literal["info", "warning", "critical"]


@dataclass(frozen=True)
class Activity:
    id: int
    at: datetime
    kind: str          # signal | order | blocked | pause | resume | kill | breaker | reconciliation | funding | exit | error | data_outage | split | backup_data
    level: Level
    message: str
    symbol: str | None = None
    data: dict[str, Any] = field(default_factory=dict)


class ActivityLog:
    def __init__(self, maxlen: int = 300) -> None:
        self._items: deque[Activity] = deque(maxlen=maxlen)
        self._last_id = 0
        self._lock = threading.Lock()
        self._store: EventStore | None = None

    def attach_store(self, store: EventStore) -> None:
        """Write through to ``store`` and reload the newest stored entries.

        Ids keep increasing past whatever is stored, so a restart never reuses one.
        """
        maxlen = self._items.maxlen or 300
        stored = store.recent(limit=maxlen)
        with self._lock:
            known = {i.id for i in self._items}
            merged = sorted([*(a for a in stored if a.id not in known), *self._items],
                            key=lambda a: a.id)
            self._items.clear()
            self._items.extend(merged[-maxlen:])
            self._last_id = max(self._last_id, store.last_id())
            self._store = store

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
            store = self._store
            if store is not None:
                # Inside the lock so rows reach the chain in id order.
                try:
                    store.append(item)
                except Exception as exc:  # noqa: BLE001 - never block trading on the feed
                    logger.error(f"Activity not saved to the database ({kind}: {message}): {exc}")
        return item

    def recent(self, limit: int = 50, after_id: int | None = None) -> list[Activity]:
        """Newest first. ``after_id`` returns only entries newer than that id (for polling)."""
        with self._lock:
            items = list(self._items)
            store = self._store
        # Memory is full and the caller wants more, or entries older than memory
        # holds (phone away a long time): only the database has them.
        full = len(items) == self._items.maxlen
        if store is not None and full and (
                limit > len(items) or (after_id is not None and after_id < items[0].id)):
            try:
                return store.recent(limit=limit, after_id=after_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Activity history read failed, using memory: {exc}")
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
                        quantity=o.quantity, status=o.status.value, order_id=o.order_id,
                        signal_id=o.signal_id)
        elif isinstance(event, RiskBreachEvent):
            self.record("breaker", event.message or event.breach_type, level="warning",
                        breach=event.breach_type)
        elif isinstance(event, ErrorEvent):
            self.record("error", f"{event.source}: {event.message}", level="warning")
