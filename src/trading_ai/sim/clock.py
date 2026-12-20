"""Simulated time: pass ``SimClock.now`` as the engine's and service's ``clock``."""

from __future__ import annotations

from datetime import UTC, datetime

import pandas as pd


class SimClock:
    """A settable clock. ``now()`` returns the timestamp of the bar being replayed."""

    def __init__(self, start: datetime | pd.Timestamp | None = None) -> None:
        self._now = _to_dt(start) if start is not None else datetime(1970, 1, 1, tzinfo=UTC)

    def now(self) -> datetime:
        return self._now

    def set(self, when: datetime | pd.Timestamp) -> None:
        self._now = _to_dt(when)


def _to_dt(value: datetime | pd.Timestamp) -> datetime:
    ts = pd.Timestamp(value)
    ts = ts.tz_localize(UTC) if ts.tzinfo is None else ts.tz_convert(UTC)
    return ts.to_pydatetime()
