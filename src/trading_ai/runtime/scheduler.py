"""
trading_ai.runtime.scheduler
============================
Decides *when* each symbol is processed, in place of ``time.sleep(interval)``.

* Intraday timeframes run just after each bar closes: bar boundaries are
  multiples of the timeframe since 00:00 UTC (``1h`` → hh:00, ``15m`` →
  hh:00/15/30/45), plus a short settle delay so the provider has the bar.
* Equities only run while the NYSE is open at that moment, so there are no
  data calls or orders at weekends, on holidays or after 16:00 New York time.
* Daily equities run once per session, a few minutes before the close (the
  day's bar is nearly complete and orders still fill today). Daily crypto runs
  just after 00:00 UTC.
* On start every symbol whose market is open is due straight away, as the old
  loop did; the rest wait for their next slot.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from trading_ai.core.models import TimeFrame
from trading_ai.runtime.calendar import MarketCalendar, Venue

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class ScheduleConfig:
    settle: timedelta = timedelta(seconds=30)
    """Wait this long after a bar boundary before fetching (provider lag)."""
    daily_before_close: timedelta = timedelta(minutes=10)
    """Daily equities run this long before the session closes."""
    run_on_start: bool = True
    """Process every open market immediately on start."""


class BarScheduler:
    """Per-symbol due times for one trading timeframe."""

    def __init__(self, timeframe: TimeFrame, calendar: MarketCalendar,
                 config: ScheduleConfig | None = None) -> None:
        self.timeframe = timeframe
        self.calendar = calendar
        self.config = config or ScheduleConfig()
        self._next: dict[str, datetime] = {}

    # ── the plan ─────────────────────────────────────────────

    def start(self, symbols: Iterable[str], now: datetime) -> None:
        """Set each symbol's first due time."""
        for sym in symbols:
            if self.config.run_on_start and self.calendar.is_open(sym, now):
                self._next[sym] = now
            else:
                self._next[sym] = self.next_due(sym, now)

    def due(self, now: datetime) -> list[str]:
        """Symbols due at ``now`` (each is then moved to its next slot)."""
        out = [s for s, t in self._next.items() if t <= now]
        for sym in out:
            self._next[sym] = self.next_due(sym, now)
        return out

    def retry(self, symbol: str, at: datetime) -> None:
        """Bring a symbol's next slot forward to ``at``."""
        if symbol in self._next and at < self._next[symbol]:
            self._next[symbol] = at

    def next_wakeup(self) -> datetime | None:
        return min(self._next.values()) if self._next else None

    def plan(self) -> dict[str, datetime]:
        """Next due time per symbol (for status screens and logs)."""
        return dict(self._next)

    # ── slot arithmetic ──────────────────────────────────────

    def next_due(self, symbol: str, after: datetime) -> datetime:
        """The first slot for ``symbol`` strictly after ``after``."""
        if self.timeframe.seconds >= TimeFrame.D1.seconds:
            return self._next_daily(symbol, after)
        venue = self.calendar.venue(symbol)
        t = after
        for _ in range(10_000):       # a fortnight of 1m bars; always ends far sooner
            slot = self._next_boundary(t) + self.config.settle
            if venue is Venue.CRYPTO or self.calendar.is_open(symbol, slot):
                return slot
            # Market shut at that slot: jump to just before the next open.
            t = max(slot, self.calendar.next_open(symbol, slot) - self.config.settle)
        raise RuntimeError(f"no schedulable slot for {symbol} after {after}")

    def _next_boundary(self, t: datetime) -> datetime:
        """Smallest bar boundary b with b + settle > t."""
        step = self.timeframe.seconds
        since = (t - self.config.settle - _EPOCH).total_seconds()
        k = int(since // step) + 1
        return _EPOCH + timedelta(seconds=k * step)

    def _next_daily(self, symbol: str, after: datetime) -> datetime:
        if self.calendar.venue(symbol) is Venue.CRYPTO:
            midnight = datetime(after.year, after.month, after.day, tzinfo=UTC)
            slot = midnight + self.config.settle
            return slot if slot > after else slot + timedelta(days=1)
        for s in self.calendar.sessions_from(after - timedelta(days=1)):
            slot = s.close - self.config.daily_before_close
            if slot > after and slot >= s.open:
                return slot
        raise RuntimeError(f"no NYSE session within 14 days of {after:%Y-%m-%d}")
