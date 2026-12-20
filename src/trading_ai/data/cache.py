"""
trading_ai.data.cache
=====================
Two-tier bar cache.

* ``MemoryCache`` — process-local TTL cache; keeps the live engine from
  hammering the vendor every bar.
* ``ParquetCache`` — optional on-disk store under ``data/cache`` so repeat
  backtests over the same history are offline and instant.
"""

from __future__ import annotations

import hashlib
import threading
import time
from pathlib import Path

import pandas as pd
from loguru import logger


class MemoryCache:
    """Thread-safe TTL cache keyed by string. ``ttl_seconds <= 0`` disables it."""

    def __init__(self, ttl_seconds: float = 60.0, max_entries: int = 256) -> None:
        self.ttl = float(ttl_seconds)
        self.max_entries = max_entries
        self._store: dict[str, tuple[float, pd.DataFrame]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> pd.DataFrame | None:
        if self.ttl <= 0:
            return None
        with self._lock:
            hit = self._store.get(key)
            if hit is None:
                return None
            ts, df = hit
            if time.monotonic() - ts > self.ttl:
                self._store.pop(key, None)
                return None
            return df.copy()

    def set(self, key: str, df: pd.DataFrame) -> None:
        if self.ttl <= 0:
            return
        with self._lock:
            if len(self._store) >= self.max_entries:
                oldest = min(self._store, key=lambda k: self._store[k][0])
                self._store.pop(oldest, None)
            self._store[key] = (time.monotonic(), df.copy())

    def clear(self) -> None:
        with self._lock:
            self._store.clear()


class ParquetCache:
    """
    Disk cache for *completed* history. Entries older than ``ttl_seconds``
    are refetched. Failures are logged and ignored — caching must never
    break data access.
    """

    def __init__(self, root: str | Path = "data/cache", ttl_seconds: float = 6 * 3600) -> None:
        self.root = Path(root)
        self.ttl = float(ttl_seconds)

    def _path(self, key: str) -> Path:
        digest = hashlib.sha1(key.encode()).hexdigest()[:20]
        return self.root / f"{digest}.parquet"

    def get(self, key: str) -> pd.DataFrame | None:
        path = self._path(key)
        try:
            if not path.exists() or time.time() - path.stat().st_mtime > self.ttl:
                return None
            return pd.read_parquet(path)
        except Exception as exc:  # corrupt file, missing engine, …
            logger.debug(f"Parquet cache read failed ({path.name}): {exc}")
            return None

    def set(self, key: str, df: pd.DataFrame) -> None:
        if df.empty:
            return
        path = self._path(key)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            df.to_parquet(tmp)
            tmp.replace(path)
        except Exception as exc:
            logger.debug(f"Parquet cache write failed ({path.name}): {exc}")
