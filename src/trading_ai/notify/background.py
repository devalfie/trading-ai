"""
trading_ai.notify.background
============================
Deliver alerts on a worker thread so a slow notification server never delays
an engine cycle or an API request.
"""

from __future__ import annotations

import queue
import threading

from loguru import logger

from trading_ai.notify.base import Alert, Notifier

_STOP = object()


class BackgroundNotifier:
    """
    Wraps another notifier. ``send`` only enqueues (bounded queue; when it is
    full the alert is dropped and counted, never blocking the caller).
    """

    def __init__(self, inner: Notifier, maxsize: int = 200, name: str = "notify") -> None:
        self.inner = inner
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
        while True:
            item = self._queue.get()
            if item is _STOP:
                return
            if isinstance(item, threading.Event):
                item.set()
                continue
            try:
                self.inner.send(item)  # type: ignore[arg-type]
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"notifier raised (ignored): {exc}")
