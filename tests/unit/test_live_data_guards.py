"""The live loop decides on finished bars only, and never goes blind quietly."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pandas as pd

from tests.unit.test_runtime_service import CAL, FakeClock, Provider, bars, ny, service
from trading_ai.core.models import TimeFrame
from trading_ai.engine.exits import Quote
from trading_ai.notify.subscriber import NotifyingSubscriber
from trading_ai.runtime.bars import closed_bars
from trading_ai.runtime.service import CycleReport, SymbolResult

LEAD = timedelta(minutes=10)


def frame(*stamps: datetime) -> pd.DataFrame:
    return pd.DataFrame({"close": range(len(stamps))}, index=pd.DatetimeIndex(stamps))


def kept(df: pd.DataFrame, now: datetime, tf: TimeFrame, symbol: str = "AAPL") -> int:
    return len(closed_bars(df, symbol, now, tf, CAL, LEAD))


def test_forming_hourly_bar_is_dropped_until_it_ends() -> None:
    df = frame(ny(2026, 12, 21, 9, 30), ny(2026, 12, 21, 10, 30))
    assert kept(df, ny(2026, 12, 21, 11, 0), TimeFrame.H1) == 1
    assert kept(df, ny(2026, 12, 21, 11, 30), TimeFrame.H1) == 2


def test_last_hourly_bar_ends_at_the_session_close() -> None:
    df = frame(ny(2026, 12, 21, 15, 30))
    assert kept(df, ny(2026, 12, 21, 16, 0), TimeFrame.H1) == 1


def test_daily_bar_counts_only_from_the_pre_close_run() -> None:
    df = frame(datetime(2026, 12, 18, tzinfo=UTC), datetime(2026, 12, 21, tzinfo=UTC))
    assert kept(df, ny(2026, 12, 21, 11, 0), TimeFrame.D1) == 1     # a restart mid-session
    assert kept(df, ny(2026, 12, 21, 15, 50), TimeFrame.D1) == 2    # the scheduled run


def test_crypto_daily_bar_waits_for_midnight() -> None:
    df = frame(datetime(2026, 12, 20, tzinfo=UTC), datetime(2026, 12, 21, tzinfo=UTC))
    now = datetime(2026, 12, 21, 0, 0, 30, tzinfo=UTC)
    assert kept(df, now, TimeFrame.D1, "BTC-USD") == 1


def test_engine_never_sees_the_forming_bar() -> None:
    now = ny(2026, 12, 21, 11, 0)
    seen: list[pd.DataFrame] = []

    class Forming(Provider):
        def get_bars(self, symbol: str, tf: TimeFrame, start: datetime,
                     end: datetime) -> pd.DataFrame:
            return bars(now, tf=tf)     # newest bar starts "now"

    svc = service(Forming(), fetch_deadline=None, timeframe=TimeFrame.H1)
    svc.engine.on_bar = lambda _sym, df: seen.append(df)        # type: ignore[method-assign]
    svc.run_cycle(now=now)
    assert seen[0].index[-1] == pd.Timestamp(now.astimezone(UTC) - timedelta(hours=1))


class Down(Provider):
    def get_bars(self, *args: Any, **kwargs: Any) -> pd.DataFrame:
        raise ConnectionError("feed blocked")


def outages(svc: Any) -> list[Any]:
    return [a for a in svc.engine.activity.recent() if a.kind == "data_outage"]


def test_outage_alerts_once_then_reports_recovery() -> None:
    svc = service(Down(), fetch_deadline=None, timeframe=TimeFrame.H1)
    for hour in (10, 11, 12, 13):
        svc.run_cycle(now=ny(2026, 12, 21, hour))
    assert [a.level for a in outages(svc)] == ["critical"]
    alert = NotifyingSubscriber(notifier=None).to_alert(outages(svc)[0])  # type: ignore[arg-type]
    assert alert is not None and alert.priority == "urgent"
    svc.provider = Provider()
    svc.run_cycle(now=ny(2026, 12, 21, 14))
    assert [a.level for a in outages(svc)] == ["info", "critical"]


def test_failed_daily_run_is_retried_the_same_day() -> None:
    clock = FakeClock(ny(2026, 12, 21, 15, 50))
    svc = service(Down(), clock=clock, fetch_deadline=None)
    svc.scheduler.start(svc.symbols, clock.now())
    svc.scheduler.due(clock.now())
    svc._retry_daily(svc.run_cycle(now=clock.now()))
    assert svc.scheduler.due(clock.now() + timedelta(seconds=60)) == svc.symbols


def test_stops_with_no_fresh_price_raise_an_alert() -> None:
    svc = service(Provider(), fetch_deadline=None)
    svc.run_cycle(now=ny(2026, 12, 21, 11))               # opens a position
    sym = svc.symbols[0]
    start = ny(2026, 12, 21, 11)
    old = {sym: Quote(100.0, start - timedelta(hours=1))}
    svc._watch_quotes([sym], old, start)
    svc._watch_quotes([sym], {}, start + timedelta(minutes=14))
    assert not outages(svc)
    svc._watch_quotes([sym], {}, start + timedelta(minutes=15))
    svc._watch_quotes([sym], {}, start + timedelta(minutes=16))
    assert [(a.symbol, a.level) for a in outages(svc)] == [(sym, "critical")]


def test_broker_outage_still_alerts_that_stops_are_not_checked() -> None:
    clock = FakeClock(ny(2026, 12, 21, 11))
    svc = service(Provider(), clock=clock, fetch_deadline=None)
    svc.run_cycle(now=clock.now())                        # opens a position
    svc.provider = Down()

    def gone(*_: Any) -> Any:
        raise ConnectionError("broker down")

    svc.engine.broker.get_position = lambda _sym: None    # type: ignore[method-assign]
    svc.engine.broker.get_positions = gone                # type: ignore[method-assign]
    for _ in range(20):
        svc.check_exits_between_bars()
        clock.advance(60)
    assert [a.symbol for a in outages(svc)] == svc.symbols


def test_no_false_alarm_on_the_first_check_of_the_next_morning() -> None:
    clock = FakeClock(ny(2026, 12, 21, 15, 50))
    svc = service(Provider(), clock=clock, fetch_deadline=None)
    svc.run_cycle(now=clock.now())
    svc.provider = Down()
    svc.check_exits_between_bars()                        # starts the 15-minute clock
    clock.t = ny(2026, 12, 21, 20)
    svc.check_exits_between_bars()                        # market shut
    clock.t = ny(2026, 12, 22, 9, 30)
    svc.check_exits_between_bars()
    assert outages(svc) == []


def test_one_dead_symbol_among_good_ones_is_not_an_outage() -> None:
    svc = service(Provider(), fetch_deadline=None)
    svc.symbols = ["AAPL", "DEAD"]
    now = ny(2026, 12, 21, 15, 50)
    for _ in range(5):
        svc._watch_data(CycleReport(now, results=[SymbolResult("DEAD", "no data")]))
    assert outages(svc) == []


def test_engine_ignores_pre_and_after_market_bars() -> None:
    # Alpaca returns extended-hours bars; research only ever used the regular session.
    df = frame(ny(2026, 12, 18, 15, 0), ny(2026, 12, 18, 17, 0),
               ny(2026, 12, 21, 7, 0), ny(2026, 12, 21, 8, 0))
    got = closed_bars(df, "AAPL", ny(2026, 12, 21, 9, 31), TimeFrame.H1, CAL, LEAD)
    assert list(got.index) == [ny(2026, 12, 18, 15, 0)]
    # A bar that straddles the open counts once it has ended.
    df = frame(ny(2026, 12, 18, 15, 0), ny(2026, 12, 21, 9, 0))
    assert kept(df, ny(2026, 12, 21, 10, 0), TimeFrame.H1) == 2
    assert kept(df, ny(2026, 12, 21, 10, 0), TimeFrame.H1, "BTC-USD") == 2


def test_session_is_looked_up_once_per_date(monkeypatch) -> None:
    calls: list[Any] = []
    real = CAL.session_on
    monkeypatch.setattr(CAL, "session_on", lambda day: calls.append(day) or real(day))
    df = frame(*(ny(2026, 12, 18, 10, m) for m in range(60)))
    assert kept(df, ny(2026, 12, 21, 11, 0), TimeFrame.M1) == 60
    assert len(calls) <= 3      # once for the filter, once for the newest bar
