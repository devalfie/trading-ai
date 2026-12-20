"""
trading_ai.notify.base
======================
Alert model, the ``Notifier`` protocol and a throttle shared by notifiers.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal, Protocol, runtime_checkable

Priority = Literal["min", "low", "default", "high", "urgent"]

PRIORITY_VALUE: dict[str, int] = {"min": 1, "low": 2, "default": 3, "high": 4, "urgent": 5}


@dataclass(frozen=True)
class Alert:
    """One push notification. Keep ``title`` short; ``message`` is one or two lines."""
    title: str
    message: str
    priority: Priority = "default"
    tags: tuple[str, ...] = ()
    kind: str = "info"          # activity kind that produced it (fill, kill, funding, ...)
    data: dict[str, object] = field(default_factory=dict, compare=False)

    @property
    def priority_value(self) -> int:
        return PRIORITY_VALUE.get(self.priority, 3)


@runtime_checkable
class Notifier(Protocol):
    """Anything that can deliver an alert. ``send`` must never raise."""

    def send(self, alert: Alert) -> bool:
        """Deliver (or queue) the alert. Returns False if it was dropped or failed."""
        ...


class NullNotifier:
    """Drops everything. Used when no notifier is configured."""

    def send(self, alert: Alert) -> bool:
        return False


class MemoryNotifier:
    """Keeps alerts in a list. Handy for tests and for a future in-app inbox."""

    def __init__(self) -> None:
        self.alerts: list[Alert] = []
        self._lock = threading.Lock()

    def send(self, alert: Alert) -> bool:
        with self._lock:
            self.alerts.append(alert)
        return True


class AlertThrottle:
    """
    Decides whether an alert may go out now.

    * token bucket: ``per_minute`` sustained, ``burst`` back-to-back
    * de-duplication: an identical (title, message) inside ``dedupe_seconds`` is dropped
    * ``urgent`` alerts (kill switch, circuit breaker) always pass
    """

    def __init__(self, per_minute: float = 20.0, burst: int = 10,
                 dedupe_seconds: float = 60.0, clock: Callable[[], float] = time.monotonic,
                 max_remembered: int = 512) -> None:
        self.rate = per_minute / 60.0
        self.burst = float(burst)
        self.dedupe = dedupe_seconds
        self._clock = clock
        self._tokens = float(burst)
        self._last = clock()
        self._seen: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._max_remembered = max_remembered
        self._lock = threading.Lock()
        self.dropped = 0

    def allow(self, alert: Alert) -> bool:
        now = self._clock()
        with self._lock:
            self._tokens = min(self.burst, self._tokens + (now - self._last) * self.rate)
            self._last = now
            if alert.priority == "urgent":
                return True
            key = (alert.title, alert.message)
            seen = self._seen.get(key)
            if seen is not None and now - seen < self.dedupe:
                self.dropped += 1
                return False
            if self._tokens < 1.0:
                self.dropped += 1
                return False
            self._tokens -= 1.0
            self._seen[key] = now
            self._seen.move_to_end(key)
            while len(self._seen) > self._max_remembered:
                self._seen.popitem(last=False)
            return True
