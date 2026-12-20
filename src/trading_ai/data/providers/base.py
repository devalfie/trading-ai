"""
trading_ai.data.providers.base
==============================
Interface every market-data source implements.

The rest of the platform only ever calls ``get_bars`` and expects a frame
that satisfies the contract in ``trading_ai.data.validation``.
"""

from __future__ import annotations

import abc
from datetime import datetime, timezone

import pandas as pd

from trading_ai.core.models import TimeFrame
from trading_ai.data.cache import MemoryCache
from trading_ai.data.validation import normalize_ohlcv


def to_utc(dt: datetime | None) -> datetime | None:
    """Interpret naive datetimes as UTC (matches ``datetime.utcnow()`` callers)."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


class DataProvider(abc.ABC):
    """Base class: handles caching, normalisation, slicing and ``limit``."""

    name: str = "base"

    def __init__(self, cache_ttl_seconds: float = 60.0) -> None:
        self._cache = MemoryCache(ttl_seconds=cache_ttl_seconds)

    # ── public API ───────────────────────────────────────────

    def get_bars(
        self,
        symbol: str,
        timeframe: TimeFrame,
        start: datetime,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> pd.DataFrame:
        """
        Return OHLCV bars for ``symbol`` in ``[start, end]``.

        ``limit`` keeps only the most recent N bars. Naive datetimes are UTC.
        """
        start_utc = to_utc(start)
        end_utc = to_utc(end) or datetime.now(timezone.utc)
        if start_utc is None or start_utc >= end_utc:
            raise ValueError(f"start ({start}) must be before end ({end_utc})")

        key = f"{self.name}|{symbol}|{timeframe.value}|{start_utc:%Y%m%d%H%M}|{end_utc:%Y%m%d%H}"
        df = self._cache.get(key)
        if df is None:
            raw = self._fetch(symbol.upper(), timeframe, start_utc, end_utc)
            df = normalize_ohlcv(raw, symbol)
            df = df[(df.index >= pd.Timestamp(start_utc)) & (df.index <= pd.Timestamp(end_utc))]
            self._cache.set(key, df)

        if limit is not None and limit > 0:
            df = df.tail(limit)
        return df

    def get_latest_price(self, symbol: str, timeframe: TimeFrame = TimeFrame.D1) -> float:
        """Last close, looking back far enough to cover weekends/holidays."""
        from datetime import timedelta

        lookback = timedelta(days=10 if timeframe == TimeFrame.D1 else 5)
        df = self.get_bars(symbol, timeframe, datetime.now(timezone.utc) - lookback)
        if df.empty:
            from trading_ai.core.exceptions import DataError

            raise DataError("No recent price", {"symbol": symbol})
        return float(df["close"].iloc[-1])

    def clear_cache(self) -> None:
        self._cache.clear()

    # ── subclass hook ────────────────────────────────────────

    @abc.abstractmethod
    def _fetch(
        self, symbol: str, timeframe: TimeFrame, start: datetime, end: datetime
    ) -> pd.DataFrame:
        """Fetch raw bars (any column case, any tz); base class normalises."""
