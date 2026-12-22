"""
trading_ai.runtime.calendar
===========================
When each market is open, so the engine never trades into a closed market.

* US equities follow the NYSE calendar (holidays and half days). It comes from
  ``exchange_calendars`` (XNYS) when installed, otherwise from a bundled table
  for 2026-2027 that a unit test checks against ``exchange_calendars``. Outside
  the table's years the fallback assumes Mon-Fri 09:30-16:00 New York time.
* Crypto (``BTC-USD``, ``ETH/USD``, ...) trades 24/7.

Everything works in aware UTC datetimes. A session is the half-open interval
``[open, close)``: at exactly 16:00 New York time the market is closed.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import Enum
from typing import Protocol
from zoneinfo import ZoneInfo

from loguru import logger

NEW_YORK = ZoneInfo("America/New_York")

_CRYPTO = re.compile(r"^[A-Z0-9]{2,10}[-/](USD|USDT|USDC|EUR|GBP|BTC|ETH)$")


class Venue(str, Enum):
    NYSE = "nyse"        # US equities and ETFs
    CRYPTO = "crypto"    # 24/7


def venue_for(symbol: str, overrides: Mapping[str, Venue] | None = None) -> Venue:
    """Which calendar a symbol trades on. ``BTC-USD`` / ``ETH/USD`` are crypto."""
    sym = symbol.strip().upper()
    if overrides and sym in overrides:
        return overrides[sym]
    return Venue.CRYPTO if _CRYPTO.match(sym) else Venue.NYSE


@dataclass(frozen=True)
class Session:
    open: datetime     # aware UTC
    close: datetime    # aware UTC, exclusive

    def contains(self, at: datetime) -> bool:
        return self.open <= at < self.close


class SessionSource(Protocol):
    def session(self, day: date) -> Session | None:
        """The trading session on this calendar date, or None if closed all day."""


# ── NYSE: bundled table (fallback) ─────────────────────────────

# Full-day closures and 13:00 early closes. Checked against exchange_calendars
# by tests/unit/test_scheduler_calendar.py; extend it each year.
NYSE_HOLIDAYS: frozenset[date] = frozenset({
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3),
    date(2026, 5, 25), date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7),
    date(2026, 11, 26), date(2026, 12, 25),
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26),
    date(2027, 5, 31), date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6),
    date(2027, 11, 25), date(2027, 12, 24),
})
NYSE_EARLY_CLOSES: frozenset[date] = frozenset({
    date(2026, 11, 27), date(2026, 12, 24),
    date(2027, 11, 26),
})
TABLE_YEARS = range(2026, 2028)


def _ny(day: date, at: time) -> datetime:
    return datetime.combine(day, at, tzinfo=NEW_YORK).astimezone(UTC)


class NyseTable:
    """NYSE sessions from the bundled table; plain weekdays outside its years."""

    def session(self, day: date) -> Session | None:
        if day.weekday() >= 5 or day in NYSE_HOLIDAYS:
            return None
        close = time(13, 0) if day in NYSE_EARLY_CLOSES else time(16, 0)
        return Session(_ny(day, time(9, 30)), _ny(day, close))


class NyseExchangeCalendars:
    """NYSE sessions from ``exchange_calendars`` (falls back to the table out of range)."""

    def __init__(self) -> None:
        import exchange_calendars as xcals
        import pandas as pd
        self._pd = pd
        self._cal = xcals.get_calendar("XNYS")
        self._first = self._cal.first_session.date()
        self._last = self._cal.last_session.date()
        self._table = NyseTable()

    def session(self, day: date) -> Session | None:
        if not (self._first <= day <= self._last):
            return self._table.session(day)
        ts = self._pd.Timestamp(day)
        if not self._cal.is_session(ts):
            return None
        return Session(self._cal.session_open(ts).to_pydatetime().astimezone(UTC),
                       self._cal.session_close(ts).to_pydatetime().astimezone(UTC))


def default_nyse() -> SessionSource:
    try:
        return NyseExchangeCalendars()
    except Exception as exc:  # not installed, or data problem
        logger.warning(f"exchange_calendars unavailable ({exc}); using the bundled NYSE table")
        return NyseTable()


# ── The calendar the engine uses ───────────────────────────────

class MarketCalendar:
    """
    Answers "is this symbol's market open now?" and "when does it next open?".

    Parameters
    ----------
    nyse      : session source for US equities (default: exchange_calendars or table)
    overrides : symbol → venue, for symbols the name rule gets wrong
    """

    def __init__(self, nyse: SessionSource | None = None,
                 overrides: Mapping[str, Venue] | None = None) -> None:
        self._nyse = nyse or default_nyse()
        self._overrides = {k.upper(): v for k, v in (overrides or {}).items()}

    def venue(self, symbol: str) -> Venue:
        return venue_for(symbol, self._overrides)

    def is_open(self, symbol: str, at: datetime) -> bool:
        at = _utc(at)
        if self.venue(symbol) is Venue.CRYPTO:
            return True
        s = self.session_at(at)
        return s is not None and s.contains(at)

    def session_at(self, at: datetime) -> Session | None:
        """The NYSE session whose New York calendar date is ``at``'s date."""
        return self._nyse.session(_utc(at).astimezone(NEW_YORK).date())

    def session_on(self, day: date) -> Session | None:
        """The NYSE session on a calendar date, or None if closed all day."""
        return self._nyse.session(day)

    def sessions_from(self, at: datetime, days: int = 14) -> list[Session]:
        """NYSE sessions starting from ``at``'s New York date, for up to ``days`` days."""
        start = _utc(at).astimezone(NEW_YORK).date()
        out = []
        for i in range(days):
            s = self._nyse.session(start + timedelta(days=i))
            if s is not None:
                out.append(s)
        return out

    def next_open(self, symbol: str, at: datetime) -> datetime:
        """``at`` itself if open, else the start of the next session."""
        at = _utc(at)
        if self.is_open(symbol, at):
            return at
        for s in self.sessions_from(at):
            if s.open > at:
                return s.open
        raise RuntimeError(f"no NYSE session within 14 days of {at:%Y-%m-%d}")


class AlwaysOpen(MarketCalendar):
    """Every market open all the time: the old loop's behaviour (tests, sims)."""

    def __init__(self) -> None:
        super().__init__(nyse=NyseTable())

    def is_open(self, symbol: str, at: datetime) -> bool:
        return True

    def next_open(self, symbol: str, at: datetime) -> datetime:
        return _utc(at)


def _utc(at: datetime) -> datetime:
    if at.tzinfo is None:
        raise ValueError("calendar times must be timezone-aware")
    return at.astimezone(UTC)
