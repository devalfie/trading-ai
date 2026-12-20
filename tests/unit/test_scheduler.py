"""runtime.scheduler: bar-close slots, market hours, daily runs, run-on-start."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from trading_ai.core.models import TimeFrame
from trading_ai.runtime.calendar import NEW_YORK, MarketCalendar, NyseTable
from trading_ai.runtime.scheduler import BarScheduler, ScheduleConfig

CAL = MarketCalendar(nyse=NyseTable())
S30 = timedelta(seconds=30)


def ny(y: int, m: int, d: int, hh: int, mm: int = 0, ss: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, ss, tzinfo=NEW_YORK).astimezone(UTC)


def sched(tf: TimeFrame, **kw: object) -> BarScheduler:
    return BarScheduler(tf, CAL, ScheduleConfig(**kw))  # type: ignore[arg-type]


def test_hourly_slot_is_bar_close_plus_settle() -> None:
    s = sched(TimeFrame.H1)
    assert s.next_due("AAPL", ny(2026, 12, 21, 10, 5)) == ny(2026, 12, 21, 11, 0, 30)
    # exactly on a slot → the next one (strictly after)
    assert s.next_due("AAPL", ny(2026, 12, 21, 11, 0, 30)) == ny(2026, 12, 21, 12, 0, 30)
    # between boundary and settle → this boundary's slot
    assert s.next_due("AAPL", ny(2026, 12, 21, 11, 0, 10)) == ny(2026, 12, 21, 11, 0, 30)


def test_fifteen_minute_slots() -> None:
    s = sched(TimeFrame.M15)
    assert s.next_due("AAPL", ny(2026, 12, 21, 10, 1)) == ny(2026, 12, 21, 10, 15, 30)


def test_no_equity_slot_after_close_weekend_or_holiday() -> None:
    s = sched(TimeFrame.H1)
    # Thursday 24 Dec is a half day (13:00 close); Friday is Christmas; then the weekend.
    after = ny(2026, 12, 24, 12, 30)
    assert s.next_due("AAPL", after) == ny(2026, 12, 28, 10, 0, 30)
    # Friday afternoon: last slot 15:00:30, the 16:00 bar would be after the close.
    assert s.next_due("AAPL", ny(2026, 12, 18, 15, 1)) == ny(2026, 12, 21, 10, 0, 30)


def test_every_equity_slot_is_inside_a_session() -> None:
    s = sched(TimeFrame.M15)
    t = ny(2026, 12, 18, 8)
    for _ in range(200):
        t = s.next_due("AAPL", t)
        assert CAL.is_open("AAPL", t), t


def test_crypto_runs_on_sunday_and_christmas() -> None:
    s = sched(TimeFrame.H1)
    sunday = datetime(2026, 12, 20, 3, 10, tzinfo=UTC)
    assert s.next_due("BTC-USD", sunday) == datetime(2026, 12, 20, 4, 0, 30, tzinfo=UTC)
    xmas = ny(2026, 12, 25, 11, 10)
    assert s.next_due("BTC-USD", xmas) == ny(2026, 12, 25, 12, 0, 30)


def test_daily_equities_run_before_close() -> None:
    s = sched(TimeFrame.D1)
    assert s.next_due("AAPL", ny(2026, 12, 21, 11)) == ny(2026, 12, 21, 15, 50)
    assert s.next_due("AAPL", ny(2026, 12, 21, 15, 50)) == ny(2026, 12, 22, 15, 50)
    assert s.next_due("AAPL", ny(2026, 12, 24, 11)) == ny(2026, 12, 24, 12, 50)   # half day
    assert s.next_due("AAPL", ny(2026, 12, 24, 13)) == ny(2026, 12, 28, 15, 50)


def test_daily_crypto_runs_after_midnight_utc() -> None:
    s = sched(TimeFrame.D1)
    t = datetime(2026, 12, 19, 10, tzinfo=UTC)
    assert s.next_due("BTC-USD", t) == datetime(2026, 12, 20, 0, 0, 30, tzinfo=UTC)


def test_start_runs_open_markets_immediately() -> None:
    s = sched(TimeFrame.H1)
    saturday = datetime(2026, 12, 19, 15, 5, tzinfo=UTC)
    s.start(["AAPL", "BTC-USD"], saturday)
    assert s.plan()["BTC-USD"] == saturday
    assert s.plan()["AAPL"] == ny(2026, 12, 21, 10, 0, 30)
    assert s.due(saturday) == ["BTC-USD"]
    assert s.next_wakeup() == datetime(2026, 12, 19, 16, 0, 30, tzinfo=UTC)


def test_each_bar_processed_once() -> None:
    s = sched(TimeFrame.H1, run_on_start=False)
    t0 = ny(2026, 12, 21, 10, 5)
    s.start(["AAPL"], t0)
    runs = []
    t = t0
    while t < ny(2026, 12, 21, 16, 30):
        if s.due(t):
            runs.append(t)
        t += timedelta(seconds=20)
    hours = [r.astimezone(NEW_YORK).hour for r in runs]
    assert hours == [11, 12, 13, 14, 15]
    assert all(r.astimezone(NEW_YORK).minute == 0 and 30 <= r.second + 0 < 50 for r in runs)
