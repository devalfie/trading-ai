"""Simulated time for the decision engine."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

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


class EngineClockShim:
    """
    Makes the engine's time-based gates follow a :class:`SimClock`.

    ``DecisionEngine`` reads the wall clock for its bar cooldown
    (``min_bars_between_signals``) and counts entries per symbol for
    ``max_signals_per_day``. Replaying a year of bars in seconds would make the
    cooldown block every signal after the first. Until the engine accepts an
    injected clock, this shim keeps the engine's per-symbol "last signal" stamps
    at the same *distance* from the wall clock as they are from simulated time,
    and resets the per-day count when the simulated date changes.

    Only this engine instance is touched; nothing global is patched.
    """

    def __init__(self, engine: Any, clock: SimClock) -> None:
        self._engine = engine
        self._clock = clock
        self._sim_last: dict[str, datetime] = {}   # symbol → sim time of last entry
        self._written: dict[str, datetime] = {}    # what we last wrote into the engine
        self._day: Any = None

    def before(self) -> None:
        """Call before the engine sees the bar at ``clock.now()``."""
        now_sim = self._clock.now()
        if now_sim.date() != self._day:
            self._day = now_sim.date()
            self._engine._signal_count_today.clear()
        wall = datetime.now(UTC)
        for sym, sim_last in self._sim_last.items():
            stamp = wall - (now_sim - sim_last)
            self._engine._last_signal[sym] = stamp
            self._written[sym] = stamp

    def after(self) -> None:
        """Call after the engine processed the bar: record entries it just made."""
        for sym, stamp in self._engine._last_signal.items():
            if stamp is not None and stamp != self._written.get(sym):
                self._sim_last[sym] = self._clock.now()
                self._written[sym] = stamp
