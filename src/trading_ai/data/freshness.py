"""
Is the bar for the session being decided actually there?

A free price feed can serve a day with no prices: the row is dropped as
unusable and the newest bar is then an older one, still well inside the age
limit. Deciding on it trades yesterday's prices as if they were today's, and
counts the day as done so it is never retried.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pandas as pd

from trading_ai.core.models import TimeFrame
from trading_ai.runtime.calendar import NEW_YORK, MarketCalendar, Venue


def missing_session(df: pd.DataFrame, symbol: str, now: datetime, timeframe: TimeFrame,
                    calendar: MarketCalendar, lead: timedelta) -> date | None:
    """
    The NYSE session whose daily bar ``df`` should end with but does not, or
    None. ``df`` holds finished bars only; a session counts from ``lead`` before
    its close. Daily equity bars only: others are covered by their age.
    """
    if (timeframe is not TimeFrame.D1 or calendar.venue(symbol) is Venue.CRYPTO
            or not isinstance(df.index, pd.DatetimeIndex) or df.empty):
        return None
    day = now.astimezone(NEW_YORK).date()
    for back in range(10):
        expected = day - timedelta(days=back)
        session = calendar.session_on(expected)
        if session is not None and now >= session.close - lead:
            return expected if df.index[-1].date() < expected else None
    return None


class DaysWithout:
    """
    Days in a row each symbol got no usable price. The all-symbols outage alert
    misses one symbol going quiet (a renamed or delisted ticker), which would
    otherwise only ever be a line in the log.
    """

    def __init__(self, limit: int = 3) -> None:
        self.limit = limit
        self._days: dict[str, set[date]] = {}

    def due(self, symbol: str, without: bool, at: datetime) -> bool:
        """Record one attempt; True the once, when ``limit`` days are reached."""
        if not without:
            self._days.pop(symbol, None)
            return False
        days = self._days.setdefault(symbol, set())
        day = at.astimezone(NEW_YORK).date()
        if day in days:
            return False
        days.add(day)
        return len(days) == self.limit
