"""
trading_ai.runtime.bars
=======================
Which price bars are finished.

Data providers include the bar that is still forming (Yahoo does, on every
timeframe). Backtests only ever decide on finished bars, so the live loop must
too, or it trades signals that were never tested: at the top of an hour the
newest bar can be seconds old, with almost no volume and no real range.

Daily equity bars are the one deliberate exception to "finished means closed":
the scheduler runs them ``daily_lead`` before the session closes, so today's bar
counts from that moment on. Earlier in the day (a restart, say) it does not.

Some feeds (Alpaca) also return pre-market and after-hours bars. They are
dropped for equities: research and backtests only used the regular session.
"""

from __future__ import annotations

import functools
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

import pandas as pd

from trading_ai.core.models import TimeFrame
from trading_ai.runtime.calendar import NEW_YORK, MarketCalendar, Session, Venue


def closed_bars(df: pd.DataFrame, symbol: str, now: datetime, timeframe: TimeFrame,
                calendar: MarketCalendar, daily_lead: timedelta) -> pd.DataFrame:
    """``df`` without the unfinished bars at its end (index = bar start times)."""
    if not isinstance(df.index, pd.DatetimeIndex):
        return df
    if timeframe.seconds < TimeFrame.D1.seconds and calendar.venue(symbol) is not Venue.CRYPTO:
        # One lookup per date: a lookup per bar took seconds on 1-minute history.
        session_on = functools.cache(calendar.session_on)
        df = df[[_in_session(stamp, timeframe, session_on) for stamp in df.index]]
    end = len(df)
    while end and not _finished(df.index[end - 1], symbol, now, timeframe,
                                calendar, daily_lead):
        end -= 1
    return df.iloc[:end]


def _start(stamp: pd.Timestamp) -> datetime:
    return (stamp.tz_localize(UTC) if stamp.tzinfo is None
            else stamp.tz_convert(UTC)).to_pydatetime()


def _in_session(stamp: pd.Timestamp, timeframe: TimeFrame,
                session_on: Callable[[date], Session | None]) -> bool:
    """Whether an intraday equity bar overlaps the regular session."""
    start = _start(stamp)
    session = session_on(start.astimezone(NEW_YORK).date())
    if session is None:
        return True      # a day the calendar doesn't know: leave the data alone
    return start < session.close and start + timedelta(seconds=timeframe.seconds) > session.open


def _finished(stamp: pd.Timestamp, symbol: str, now: datetime, timeframe: TimeFrame,
              calendar: MarketCalendar, daily_lead: timedelta) -> bool:
    start = _start(stamp)
    end = start + timedelta(seconds=timeframe.seconds)
    if calendar.venue(symbol) is Venue.CRYPTO or timeframe.seconds > TimeFrame.D1.seconds:
        return end <= now
    if timeframe == TimeFrame.D1:
        # Daily bars are stamped with their date (midnight UTC or New York).
        session = calendar.session_on(start.date())
        return end <= now if session is None else now >= session.close - daily_lead
    session = calendar.session_on(start.astimezone(NEW_YORK).date())
    if session is not None and start < session.close:
        end = min(end, session.close)      # the last bar of a day is cut short
    return end <= now
