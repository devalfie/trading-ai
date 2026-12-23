"""
An approximate dollars-per-pound rate, for showing pound figures.

Display only: nothing that sizes, limits or records a trade may use it. The
source is Yahoo's ``GBPUSD=X`` daily close. No rate, or one more than
``MAX_AGE_DAYS`` old, means no pound figure at all, so the app works offline.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pandas as pd
from loguru import logger

from trading_ai.core.models import TimeFrame

SYMBOL = "GBPUSD=X"
MAX_AGE_DAYS = 4            # covers a long weekend
REFRESH_SECONDS = 3600.0
RETRY_SECONDS = 300.0       # after a failed download


@dataclass(frozen=True)
class Rate:
    dollars_per_pound: float
    day: date

    def pounds(self, dollars: float) -> float:
        return dollars / self.dollars_per_pound


def daily_rate(provider: Any, asof: date) -> Rate | None:
    """The last close on or before ``asof``, or None."""
    end = datetime.combine(asof + timedelta(days=1), datetime.max.time())
    try:
        df = provider.get_bars(SYMBOL, TimeFrame.D1, start=end - timedelta(days=15), end=end)
        close = df["close"].dropna()
        # London midnight is the previous evening in UTC for half the year.
        index = pd.DatetimeIndex(close.index)
        index = index.tz_localize(UTC) if index.tz is None else index
        days = index.tz_convert("Europe/London").date
        keep = (days <= asof) & (days >= asof - timedelta(days=MAX_AGE_DAYS))
        value, day = float(close[keep].iloc[-1]), days[keep][-1]
    except Exception as exc:  # noqa: BLE001 - a missing rate only hides a figure
        logger.debug(f"No pound rate for {asof}: {exc}")
        return None
    return Rate(value, day) if 0.5 < value < 3.0 else None


def _today() -> date:
    return datetime.now(UTC).date()


class PoundRate:
    """
    The latest rate, refreshed in the background so no request waits for a
    download. ``current()`` is None until the first one arrives.
    """

    def __init__(self, provider: Any, today: Callable[[], date] = _today,
                 clock: Callable[[], float] = time.monotonic,
                 background: bool = True) -> None:
        self._provider = provider
        self._today = today
        self._clock = clock
        self._background = background
        self._lock = threading.Lock()
        self._rate: Rate | None = None
        self._due = float("-inf")

    def current(self) -> Rate | None:
        with self._lock:
            due = self._clock() >= self._due
            if due:
                self._due = self._clock() + RETRY_SECONDS
        if due:
            if self._background:
                threading.Thread(target=self._refresh, name="pound-rate", daemon=True).start()
            else:
                self._refresh()
        rate = self._rate
        if rate is None or (self._today() - rate.day).days > MAX_AGE_DAYS:
            return None
        return rate

    def _refresh(self) -> None:
        rate = daily_rate(self._provider, self._today())
        if rate is None:
            return
        with self._lock:
            self._rate = rate
            self._due = self._clock() + REFRESH_SECONDS


def pound_rate_from_env() -> PoundRate | None:
    """None when prices are invented or read from files: no real rate then."""
    if os.environ.get("TRADING_AI_DATA_PROVIDER", "").lower() in ("synthetic", "csv"):
        return None
    from trading_ai.data.providers import YFinanceProvider

    # Always Yahoo: the broker's data feed has no currencies.
    rate = PoundRate(YFinanceProvider(cache_ttl_seconds=0))
    rate.current()          # start the first download now
    return rate
