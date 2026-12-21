"""
Hot standby: a second engine that waits for the book's lease and takes over
when the active engine's heartbeat stops.

The active engine holds an :class:`~trading_ai.runtime.lease.EngineLease`
and renews it every ``ttl / 3`` seconds. A standby process for the same book
polls the lease:

* **SQLite**: the lease row only becomes free once its ``expires_at`` has
  passed, i.e. the active engine has missed renewals for a full TTL (crash,
  hang, host down, network split from the database).
* **PostgreSQL**: the advisory lock is freed the moment the active engine's
  database session dies, so takeover is near instant on a crash.

Either way taking the lease is atomic, so two standbys can never both win.
If the old engine was only *partitioned* (still alive, can't reach the
database), its own heartbeat fails to renew and its ``on_lost`` handler
pauses it, so it stops placing orders before or as the standby starts.

Standby must wait **before** the engine restores state or writes a run row:
a paper book's cash and positions are loaded from the database at startup,
and loading them hours before takeover would trade on stale state. Typical
wiring in ``run``::

    lease = EngineLease(store.engine, book)
    if standby:
        Standby(lease, notify=alert).wait(stop=shutdown_event)  # blocks
    else:
        lease.acquire()
    ... restore state, start recorder, reconcile, start heartbeat ...

Only meaningful for a stable book (a real broker account or ``--paper-book``):
a plain paper run gets a fresh ``run:<uuid>`` book that nobody else holds.
"""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from loguru import logger

from trading_ai.runtime.lease import EngineLease, LeaseHeldError


class StandbyState(StrEnum):
    WAITING = "waiting"     # another engine holds the lease
    ACTIVE = "active"       # we took the lease; the engine should start
    STOPPED = "stopped"     # told to stop (or timed out) while waiting


@dataclass
class StandbyStatus:
    book: str
    state: StandbyState = StandbyState.WAITING
    holder: dict[str, Any] | None = None    # last seen holder (SQLite only)
    waiting_since: float | None = None
    took_over_at: float | None = None
    polls: int = 0
    errors: int = 0
    last_error: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"book": self.book, "state": self.state.value, "holder": self.holder,
                "waiting_since": self.waiting_since, "took_over_at": self.took_over_at,
                "polls": self.polls, "errors": self.errors, "last_error": self.last_error}


class Standby:
    """
    Wait for ``lease`` and take it once the active engine stops renewing.

    Parameters
    ----------
    lease        : the (not yet held) lease for the book to guard
    poll_seconds : how often to try; default ``lease.ttl / 3`` (the active
                   engine's renewal interval), so worst-case takeover is about
                   ``ttl + poll`` after the last renewal on SQLite
    jitter       : random fraction added to each wait so several standbys
                   don't poll in lockstep
    notify       : called with a one-line message on takeover (ntfy/push)
    on_poll      : called with the status after each failed attempt
    """

    def __init__(self, lease: EngineLease, *, poll_seconds: float | None = None,
                 jitter: float = 0.2,
                 notify: Callable[[str], None] | None = None,
                 on_poll: Callable[[StandbyStatus], None] | None = None,
                 clock: Callable[[], float] = time.time,
                 rng: random.Random | None = None) -> None:
        poll = poll_seconds if poll_seconds is not None else lease.ttl / 3
        if poll <= 0:
            raise ValueError("poll_seconds must be positive")
        if not 0 <= jitter <= 1:
            raise ValueError("jitter must be between 0 and 1")
        self.lease = lease
        self.poll = poll
        self.jitter = jitter
        self.notify = notify
        self.on_poll = on_poll
        self._clock = clock
        self._rng = rng or random.Random()
        self.status = StandbyStatus(book=lease.book)

    def try_take(self) -> bool:
        """One attempt. True if we now hold the lease."""
        if self.lease.held:
            return True
        self.status.polls += 1
        try:
            self.lease.acquire()
        except LeaseHeldError as exc:
            self.status.holder = exc.holder or None
            return False
        except Exception as exc:  # noqa: BLE001 - database blip: keep waiting
            self.status.errors += 1
            self.status.last_error = str(exc)
            logger.warning(f"Standby for {self.lease.book!r}: lease check failed ({exc})")
            return False
        return True

    def wait(self, stop: threading.Event | None = None,
             timeout: float | None = None) -> bool:
        """
        Block until the lease is ours (True) or ``stop`` is set / ``timeout``
        seconds pass (False). On True the caller owns the lease and must start
        its heartbeat and release it on shutdown, exactly as after
        ``lease.acquire()``.
        """
        stop = stop or threading.Event()
        start = self._clock()
        self.status.state = StandbyState.WAITING
        self.status.waiting_since = start
        announced = False
        while not stop.is_set():
            if self.try_take():
                return self._took_over(start)
            if not announced:
                who = self.status.holder or {}
                logger.info(f"Standby: book {self.lease.book!r} is held"
                            + (f" by {who.get('host')} pid {who.get('pid')}" if who else "")
                            + f"; checking every {self.poll:g}s")
                announced = True
            if self.on_poll is not None:
                self.on_poll(self.status)
            delay = self.poll * (1 + self._rng.uniform(0, self.jitter))
            if timeout is not None:
                left = timeout - (self._clock() - start)
                if left <= 0:
                    break
                delay = min(delay, left)
            stop.wait(delay)
        self.status.state = StandbyState.STOPPED
        return False

    def _took_over(self, start: float) -> bool:
        now = self._clock()
        self.status.state = StandbyState.ACTIVE
        self.status.took_over_at = now
        waited = now - start
        prev = self.status.holder or {}
        if self.status.polls <= 1:
            msg = f"Engine for {self.lease.book} started (lease was free)"
            logger.info(msg)
        else:
            msg = (f"Standby took over {self.lease.book} after {waited:.0f}s"
                   + (f" (previous engine: {prev.get('host')} pid {prev.get('pid')})"
                      if prev else ""))
            logger.critical(msg)
            if self.notify is not None:
                try:
                    self.notify(msg)
                except Exception as exc:  # noqa: BLE001 - an alert must never block takeover
                    logger.warning(f"Standby takeover alert failed: {exc}")
        return True
