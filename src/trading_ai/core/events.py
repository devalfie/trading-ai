"""
trading_ai.core.events
======================
Lightweight synchronous/async event bus used to decouple the data feed,
decision engine, risk manager, order manager, and portfolio tracker.

Pattern: classic publish-subscribe.
  - Publishers push events to the bus.
  - Subscribers register handlers for specific event types.
  - The bus dispatches events in O(n) to all matching handlers.

Thread-safety: the synchronous bus uses a threading.Lock so it is safe
to publish from data-feed threads and subscribe from the main thread.
"""

from __future__ import annotations

import asyncio
import threading
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from trading_ai.core.models import (
    Bar,
    Fill,
    Order,
    PortfolioSnapshot,
    Signal,
)

# ══════════════════════════════════════════════════════════════
#  Event base & concrete types
# ══════════════════════════════════════════════════════════════

@dataclass(frozen=True, slots=True)
class Event:
    """Base event — all events carry a UTC timestamp."""
    timestamp: datetime = field(default_factory=datetime.utcnow)
    event_id:  str = field(default_factory=lambda: __import__('uuid').uuid4().hex)


@dataclass(frozen=True, slots=True)
class MarketDataEvent(Event):
    """Fired by the data feed whenever a new Bar is ready."""
    bar: Bar = field(default_factory=lambda: None)  # type: ignore[assignment]


@dataclass(frozen=True, slots=True)
class SignalEvent(Event):
    """Fired by the decision engine when it generates a tradeable signal."""
    signal: Signal = field(default_factory=lambda: None)  # type: ignore[assignment]


@dataclass(frozen=True, slots=True)
class OrderEvent(Event):
    """Fired when an order is created, updated, or finalised."""
    order: Order = field(default_factory=lambda: None)  # type: ignore[assignment]
    action: str  = "created"   # created | updated | cancelled | rejected


@dataclass(frozen=True, slots=True)
class FillEvent(Event):
    """Fired by the broker when an order (partially) fills."""
    fill: Fill = field(default_factory=lambda: None)  # type: ignore[assignment]


@dataclass(frozen=True, slots=True)
class PortfolioEvent(Event):
    """Fired by the portfolio manager after every state update."""
    snapshot: PortfolioSnapshot = field(default_factory=lambda: None)  # type: ignore


@dataclass(frozen=True, slots=True)
class RiskBreachEvent(Event):
    """
    Fired by the risk manager when a hard limit is breached.
    The trading engine must halt new orders on receipt.
    """
    breach_type: str  = ""     # "daily_loss" | "drawdown" | "exposure" | ...
    breach_value: float = 0.0
    limit_value:  float = 0.0
    message:      str = ""


@dataclass(frozen=True, slots=True)
class HeartbeatEvent(Event):
    """Periodic heartbeat from the data feed / scheduler."""
    source: str = "scheduler"


@dataclass(frozen=True, slots=True)
class ErrorEvent(Event):
    """Propagates non-fatal errors for logging / alerting."""
    source:    str = ""
    message:   str = ""
    exception: Any = None


# ── type aliases ─────────────────────────────────────────────
AnyEvent = (
    MarketDataEvent | SignalEvent | OrderEvent | FillEvent
    | PortfolioEvent | RiskBreachEvent | HeartbeatEvent | ErrorEvent
)
Handler = Callable[[AnyEvent], None]


# ══════════════════════════════════════════════════════════════
#  Synchronous EventBus
# ══════════════════════════════════════════════════════════════

class EventBus:
    """
    Thread-safe synchronous event bus.

    Usage
    -----
    bus = EventBus()

    @bus.subscribe(SignalEvent)
    def on_signal(event: SignalEvent) -> None:
        print(event.signal.explain())

    bus.publish(SignalEvent(signal=my_signal))
    """

    def __init__(self) -> None:
        self._handlers: dict[type, list[Handler]] = defaultdict(list)
        self._lock = threading.Lock()

    def subscribe(self, event_type: type) -> Callable[[Handler], Handler]:
        """Decorator: register a handler for a specific event type."""
        def decorator(handler: Handler) -> Handler:
            with self._lock:
                self._handlers[event_type].append(handler)
            return handler
        return decorator

    def register(self, event_type: type, handler: Handler) -> None:
        """Imperative alternative to the @subscribe decorator."""
        with self._lock:
            self._handlers[event_type].append(handler)

    def unregister(self, event_type: type, handler: Handler) -> bool:
        """Remove a handler. Returns True if it was found."""
        with self._lock:
            try:
                self._handlers[event_type].remove(handler)
                return True
            except ValueError:
                return False

    def publish(self, event: AnyEvent) -> None:
        """
        Dispatch an event to all registered handlers synchronously.

        Handlers are called in registration order. Exceptions in one
        handler do NOT prevent other handlers from receiving the event.
        """
        with self._lock:
            handlers = list(self._handlers.get(type(event), []))

        for handler in handlers:
            try:
                handler(event)
            except Exception as exc:  # noqa: BLE001
                # Avoid cascading failures — log and continue
                import sys
                print(f"[EventBus] Handler {handler.__name__!r} raised: {exc}", file=sys.stderr)

    def clear(self) -> None:
        """Remove all handlers (useful between tests)."""
        with self._lock:
            self._handlers.clear()

    @property
    def handler_count(self) -> int:
        return sum(len(v) for v in self._handlers.values())


# ══════════════════════════════════════════════════════════════
#  Async EventBus (for live async environments)
# ══════════════════════════════════════════════════════════════

class AsyncEventBus:
    """
    asyncio-compatible event bus — publishes events via asyncio.Queue
    and dispatches to coroutine handlers.

    Usage
    -----
    bus = AsyncEventBus()
    bus.subscribe(SignalEvent, my_coroutine)
    await bus.start()
    await bus.publish(SignalEvent(signal=my_signal))
    """

    def __init__(self, maxsize: int = 1000) -> None:
        self._queue: asyncio.Queue[AnyEvent] = asyncio.Queue(maxsize=maxsize)
        self._handlers: dict[type, list[Callable]] = defaultdict(list)
        self._running = False

    def subscribe(self, event_type: type, coro: Callable) -> None:
        self._handlers[event_type].append(coro)

    async def publish(self, event: AnyEvent) -> None:
        await self._queue.put(event)

    async def start(self) -> None:
        self._running = True
        while self._running:
            try:
                event = await asyncio.wait_for(self._queue.get(), timeout=1.0)
                handlers = self._handlers.get(type(event), [])
                await asyncio.gather(*(h(event) for h in handlers), return_exceptions=True)
                self._queue.task_done()
            except TimeoutError:
                continue

    async def stop(self) -> None:
        self._running = False
        await self._queue.join()


# ── Module-level default bus (opt-in singleton) ─────────────
_default_bus: EventBus | None = None


def get_event_bus() -> EventBus:
    """Return (or create) the module-level default EventBus."""
    global _default_bus
    if _default_bus is None:
        _default_bus = EventBus()
    return _default_bus
