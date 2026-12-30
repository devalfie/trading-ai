"""
Single-writer lease per book, so two engines can never trade the same book.

Two engines on one book would each think they own the positions: both send
orders, both write fills, and reconciliation fights itself. The lease makes
the second engine refuse to start (exit code ``EXIT_LEASE_HELD``).

How it holds the lease:

* **PostgreSQL**: a session-level advisory lock (``pg_try_advisory_lock``)
  on a dedicated connection kept open for the engine's life. If the process
  dies, the connection closes and Postgres frees the lock at once.
* **Anything else (SQLite)**: a row in ``engine_lease`` with an expiry time.
  The holder renews it from a background thread; a crashed engine's row
  simply expires after ``ttl_seconds`` and the next engine takes over.
  Taking over is one conditional ``UPDATE`` so two starters can't both win.

Usage::

    lease = EngineLease(store.engine, book)
    lease.acquire()                       # raises LeaseHeldError if taken
    lease.start_heartbeat(on_lost=lambda why: engine.pause(why))
    ...
    lease.release()
"""

from __future__ import annotations

import hashlib
import os
import socket
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

from loguru import logger
from sqlalchemy import (
    Column,
    Float,
    Integer,
    MetaData,
    String,
    Table,
    delete,
    insert,
    select,
    text,
    update,
)
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError

# Exit status for "another engine already runs this book". Distinct from 1 so
# systemd can be told not to treat it as a crash (RestartPreventExitStatus=75).
EXIT_LEASE_HELD = 75   # EX_TEMPFAIL

metadata = MetaData()

engine_lease = Table(
    "engine_lease", metadata,
    Column("book", String(128), primary_key=True),
    Column("owner", String(64), nullable=False),
    Column("host", String(255), nullable=False),
    Column("pid", Integer, nullable=False),
    Column("acquired_at", Float, nullable=False),    # unix seconds; floats compare the
    Column("expires_at", Float, nullable=False),     # same on SQLite and Postgres
)


class LeaseHeldError(RuntimeError):
    """Another live engine holds the lease for this book."""

    def __init__(self, book: str, holder: dict[str, Any] | None = None) -> None:
        self.book = book
        self.holder = holder or {}
        who = (f" by {self.holder.get('host')} pid {self.holder.get('pid')}"
               if self.holder.get("host") else "")
        super().__init__(f"book {book!r} is already being traded{who}; "
                         "stop the other engine first")


class LeaseLostError(RuntimeError):
    """This engine no longer holds its lease (expired and taken, or row removed)."""


def _advisory_key(book: str) -> int:
    """Stable signed 64-bit key for pg advisory locks (hashtext() isn't stable across versions)."""
    digest = hashlib.sha256(f"trading-ai:book:{book}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


class EngineLease:
    def __init__(self, engine: Engine, book: str, ttl_seconds: float = 30.0,
                 clock: Callable[[], float] = time.time) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self.engine = engine
        self.book = book
        self.ttl = ttl_seconds
        self.owner = uuid.uuid4().hex
        self._clock = clock
        self._held = False
        self.taken = False      # another engine has it, not merely a failed renewal
        self._pg_conn: Connection | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._is_pg = engine.dialect.name == "postgresql"
        if not self._is_pg:
            metadata.create_all(engine)

    @property
    def held(self) -> bool:
        return self._held

    # ── acquire / renew / release ───────────────────────────

    def acquire(self) -> None:
        """Take the lease or raise ``LeaseHeldError``. Idempotent while held."""
        if self._held:
            return
        if self._is_pg:
            self._acquire_pg()
        else:
            self._acquire_row()
        self._held = True
        logger.info(f"Engine lease acquired for book {self.book!r}")

    def _acquire_pg(self) -> None:
        conn = self.engine.connect()
        try:
            got = conn.execute(text("SELECT pg_try_advisory_lock(:k)"),
                               {"k": _advisory_key(self.book)}).scalar()
            conn.commit()   # don't sit idle-in-transaction; session locks survive commits
        except Exception:
            conn.close()
            raise
        if not got:
            conn.close()
            raise LeaseHeldError(self.book)
        self._pg_conn = conn

    def _acquire_row(self) -> None:
        now = self._clock()
        values = {"owner": self.owner, "host": socket.gethostname(), "pid": os.getpid(),
                  "acquired_at": now, "expires_at": now + self.ttl}
        t = engine_lease
        with self.engine.begin() as conn:
            # Take over only an expired row: the WHERE makes this atomic.
            taken = conn.execute(update(t).where(t.c.book == self.book, t.c.expires_at < now)
                                 .values(**values)).rowcount
            if taken:
                return
            try:
                with conn.begin_nested():
                    conn.execute(insert(t).values(book=self.book, **values))
                return
            except IntegrityError:
                pass   # a live row exists (or another starter just inserted one)
            holder = conn.execute(select(t).where(t.c.book == self.book)).mappings().first()
        raise LeaseHeldError(self.book, dict(holder) if holder else None)

    def renew(self) -> None:
        """Push the expiry forward. Raises ``LeaseLostError`` if we no longer hold it."""
        if not self._held:
            raise LeaseLostError(f"lease for {self.book!r} is not held")
        if self._is_pg:
            assert self._pg_conn is not None
            try:
                self._pg_conn.execute(text("SELECT 1")).scalar()
                self._pg_conn.commit()
            except Exception as exc:
                # Connection gone means Postgres already released the lock.
                self._held = False
                raise LeaseLostError(f"lease connection for {self.book!r} lost: {exc}") from exc
            return
        now = self._clock()
        t = engine_lease
        with self.engine.begin() as conn:
            n = conn.execute(update(t).where(t.c.book == self.book, t.c.owner == self.owner)
                             .values(expires_at=now + self.ttl)).rowcount
        if not n:
            self._held = False
            self.taken = True
            raise LeaseLostError(f"lease for {self.book!r} was taken by another engine")

    def release(self) -> None:
        """Stop the heartbeat and give the lease up. Safe to call more than once."""
        self.stop_heartbeat()
        if not self._held:
            return
        self._held = False
        try:
            if self._is_pg:
                if self._pg_conn is not None:
                    self._pg_conn.execute(text("SELECT pg_advisory_unlock(:k)"),
                                          {"k": _advisory_key(self.book)})
                    self._pg_conn.commit()
            else:
                t = engine_lease
                with self.engine.begin() as conn:
                    conn.execute(delete(t).where(t.c.book == self.book, t.c.owner == self.owner))
        except Exception as exc:  # noqa: BLE001 - the row/lock will expire on its own
            logger.warning(f"Engine lease release for {self.book!r} failed: {exc}")
        finally:
            if self._pg_conn is not None:
                self._pg_conn.close()
                self._pg_conn = None
        logger.info(f"Engine lease released for book {self.book!r}")

    # ── heartbeat ───────────────────────────────────────────

    def start_heartbeat(self, on_lost: Callable[[str], None] | None = None,
                        interval: float | None = None) -> None:
        """Renew from a daemon thread every ``ttl / 3`` seconds.

        ``on_lost(reason)`` is called once if the lease is lost; wire it to
        pause or kill the engine, because another engine may now own the book.
        A renewal that fails for a transient reason (database briefly locked)
        is retried until the lease would actually have expired.
        """
        if self._thread is not None:
            return
        every = interval if interval is not None else self.ttl / 3
        self._stop.clear()

        def run() -> None:
            last_ok = self._clock()
            while not self._stop.wait(every):
                try:
                    self.renew()
                    last_ok = self._clock()
                except LeaseLostError as exc:
                    self._lost(on_lost, str(exc))
                    return
                except Exception as exc:  # noqa: BLE001
                    if self._clock() - last_ok >= self.ttl:
                        self._held = False
                        self._lost(on_lost, f"could not renew lease for {self.ttl:g}s: {exc}")
                        return
                    logger.warning(f"Engine lease renewal failed (will retry): {exc}")

        self._thread = threading.Thread(target=run, name=f"lease-{self.book}", daemon=True)
        self._thread.start()

    def _lost(self, on_lost: Callable[[str], None] | None, reason: str) -> None:
        logger.critical(f"ENGINE LEASE LOST for book {self.book!r}: {reason}")
        if on_lost is not None:
            try:
                on_lost(reason)
            except Exception as exc:  # noqa: BLE001
                logger.critical(f"lease on_lost handler failed: {exc}")

    def stop_heartbeat(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)
        self._thread = None

    # ── context manager ─────────────────────────────────────

    def __enter__(self) -> EngineLease:
        self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()

    def holder(self) -> dict[str, Any] | None:
        """Who holds the row lease now (SQLite only; None on Postgres or when free)."""
        if self._is_pg:
            return None
        with self.engine.connect() as conn:
            row = conn.execute(select(engine_lease).where(
                engine_lease.c.book == self.book)).mappings().first()
        return dict(row) if row else None
