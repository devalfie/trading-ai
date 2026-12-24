"""
trading_ai.notify.background
============================
Deliver alerts on a worker thread so a slow notification server never delays
an engine cycle or an API request.

A high or urgent alert that could not be delivered (the laptop was offline) is
kept and tried again for up to an hour.
"""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime

from loguru import logger

from trading_ai.notify.base import Alert, Notifier

_STOP = object()
_RETRY_PRIORITIES = ("high", "urgent")
_RETRY_FOR = 3600.0      # later than this, the news is too old to act on
_RETRY_KEEP = 50


class BackgroundNotifier:
    """
    Wraps another notifier. ``send`` only enqueues (bounded queue; when it is
    full the alert is dropped and counted, never blocking the caller).
    """

    def __init__(self, inner: Notifier, maxsize: int = 200, name: str = "notify",
                 retry_every: float = 90.0) -> None:       # above the throttle's 60 s dedupe
        self.inner = inner
        self.retry_every = retry_every
        self._undelivered: list[tuple[float, Alert]] = []
        self.dropped = 0
        self._queue: queue.Queue[object] = queue.Queue(maxsize=maxsize)
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()

    def send(self, alert: Alert) -> bool:
        try:
            self._queue.put_nowait(alert)
            return True
        except queue.Full:
            self.dropped += 1
            return False

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until queued alerts are delivered. Returns False on timeout."""
        done = threading.Event()
        try:
            self._queue.put(done, timeout=timeout)
        except queue.Full:
            return False
        return done.wait(timeout)

    def close(self, timeout: float = 5.0) -> None:
        try:
            self._queue.put(_STOP, timeout=timeout)
        except queue.Full:
            return
        self._thread.join(timeout)

    def _run(self) -> None:
        next_retry = 0.0
        while True:
            try:
                wait = max(0.0, next_retry - time.monotonic()) if self._undelivered else None
                item: object = self._queue.get(timeout=wait)
            except queue.Empty:
                item = None
            if item is _STOP:
                return
            if isinstance(item, threading.Event):
                item.set()
                continue
            back_online = False
            if isinstance(item, Alert):
                back_online = self._deliver(item)
            if self._undelivered and (back_online or time.monotonic() >= next_retry):
                self._retry()
                next_retry = time.monotonic() + self.retry_every

    def _deliver(self, alert: Alert) -> bool:
        # Only a notifier that counts failures can tell "offline" from "throttled".
        failed = getattr(self.inner, "failed", None)
        if self._send(alert):
            return True
        if (failed is not None and getattr(self.inner, "failed", failed) > failed
                and alert.priority in _RETRY_PRIORITIES):
            note = f" (sent late; raised {datetime.now(UTC):%H:%M} UTC)"
            late = replace(alert, message=alert.message[:900] + note)
            self._undelivered = [*self._undelivered, (time.monotonic(), late)][-_RETRY_KEEP:]
        return False

    def _retry(self) -> None:
        """Oldest first; stop at the first failure, the rest would fail too."""
        now = time.monotonic()
        self._undelivered = [(at, a) for at, a in self._undelivered if now - at < _RETRY_FOR]
        while self._undelivered and self._send(self._undelivered[0][1]):
            self._undelivered.pop(0)

    def _send(self, alert: Alert) -> bool:
        try:
            return self.inner.send(alert)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"notifier raised (ignored): {exc}")
            return False
