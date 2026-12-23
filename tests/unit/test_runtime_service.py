"""runtime.service.TradingService: deadlines, stale data, closed markets, run_forever."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from typing import Any

import pandas as pd
import pytest

from tests.unit.test_limits import _engine
from trading_ai.core.models import TimeFrame
from trading_ai.runtime.calendar import NEW_YORK, AlwaysOpen, MarketCalendar, NyseTable
from trading_ai.runtime.service import CycleReport, ServiceConfig, TradingService

CAL = MarketCalendar(nyse=NyseTable())


def ny(y: int, m: int, d: int, hh: int, mm: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=NEW_YORK).astimezone(UTC)


def bars(end: datetime, n: int = 5, tf: TimeFrame = TimeFrame.D1) -> pd.DataFrame:
    idx = pd.date_range(end=end, periods=n, freq=pd.Timedelta(seconds=tf.seconds), tz="UTC")
    return pd.DataFrame({"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0,
                         "volume": 1e6}, index=idx)


class Provider:
    def __init__(self, clock: Any = None, hang: set[str] | None = None) -> None:
        self.calls: list[tuple[str, datetime]] = []
        self.clock = clock
        self.hang = hang or set()
        self.release = threading.Event()

    def get_bars(self, symbol: str, tf: TimeFrame, start: datetime, end: datetime) -> pd.DataFrame:
        self.calls.append((symbol, end))
        if symbol in self.hang:
            self.release.wait(10)
        return bars(end.replace(tzinfo=UTC), tf=tf)


class FakeClock:
    def __init__(self, t: datetime) -> None:
        self.t = t
        self.mono = 0.0

    def now(self) -> datetime:
        return self.t

    def monotonic(self) -> float:
        return self.mono

    def advance(self, seconds: float) -> None:
        self.t += timedelta(seconds=seconds)
        self.mono += seconds


def service(provider: Provider, clock: FakeClock | None = None, **cfg: Any) -> TradingService:
    eng, _ = _engine()
    cfg.setdefault("timeframe", TimeFrame.D1)
    kw: dict[str, Any] = {}
    if clock is not None:
        kw = {"clock": clock.now, "monotonic": clock.monotonic, "sleep": clock.advance}
    return TradingService(eng, provider, config=ServiceConfig(**cfg), calendar=kw.pop(
        "calendar", CAL), **kw)


def test_run_cycle_trades_an_open_market() -> None:
    svc = service(Provider(), fetch_deadline=None)
    r = svc.run_cycle(now=ny(2026, 12, 21, 11))
    assert [x.status for x in r.results] == ["signal"]
    assert len(svc.engine.broker.get_positions()) == 1


def test_run_cycle_skips_closed_market_without_data_calls() -> None:
    p = Provider()
    svc = service(p)
    r = svc.run_cycle(now=ny(2026, 12, 25, 11))       # Christmas
    assert r.results == [] and p.calls == []
    assert svc.engine.broker.get_positions() == []


def test_hung_provider_is_cut_off_and_logged() -> None:
    p = Provider(hang={"AAPL"})
    svc = service(p, fetch_deadline=0.2)
    t0 = datetime.now(UTC)
    r = svc.run_cycle(["AAPL"], now=ny(2026, 12, 21, 11))
    p.release.set()
    assert (datetime.now(UTC) - t0).total_seconds() < 3
    assert r.results[0].status == "timeout"
    assert any(a.kind == "data_timeout" and a.level == "warning"
               for a in svc.engine.activity.recent(500))
    assert svc.engine.broker.get_positions() == []


def test_stale_bar_skipped() -> None:
    class Old(Provider):
        def get_bars(self, symbol, tf, start, end):  # type: ignore[no-untyped-def]
            return bars(end.replace(tzinfo=UTC) - timedelta(days=10), tf=tf)
    svc = service(Old())
    r = svc.run_cycle(["AAPL"], now=ny(2026, 12, 21, 11))
    assert r.results[0].status == "stale"
    assert any(a.kind == "stale_data" for a in svc.engine.activity.recent(500))


def test_provider_error_is_contained() -> None:
    class Boom(Provider):
        def get_bars(self, symbol, tf, start, end):  # type: ignore[no-untyped-def]
            raise ConnectionError("feed down")
    r = service(Boom()).run_cycle(["AAPL"], now=ny(2026, 12, 21, 11))
    assert r.results[0].status == "error" and "feed down" in (r.results[0].detail or "")


def test_weekend_run_makes_no_data_calls_and_keeps_heartbeat() -> None:
    clock = FakeClock(ny(2026, 12, 19, 9))            # Saturday morning
    p = Provider()
    svc = service(p, clock, timeframe=TimeFrame.H1)
    beats: list[datetime] = []
    real = svc.engine.heartbeat
    svc.engine.heartbeat = lambda **kw: (beats.append(clock.t), real(**kw))  # type: ignore
    housekeeping = []
    svc.housekeeping = lambda: housekeeping.append(clock.t)  # type: ignore[method-assign]

    def stop_at_monday_open(seconds: float) -> None:
        clock.advance(seconds)
        if clock.t >= ny(2026, 12, 21, 10, 1):
            svc.stop()
    svc._sleep = stop_at_monday_open
    svc.run_forever()

    assert [c[0] for c in p.calls] == ["AAPL"]       # only Monday 10:00:30
    gaps = [(b - a).total_seconds() for a, b in zip(beats, beats[1:], strict=False)]
    assert max(gaps) <= 30 + 1
    assert len(housekeeping) >= 2 * 24 * 12 - 5       # every 5 min over the weekend


def test_scheduled_hourly_cycles_on_a_weekday() -> None:
    clock = FakeClock(ny(2026, 12, 21, 9))
    p = Provider()
    svc = service(p, clock, timeframe=TimeFrame.H1)

    def until_close(seconds: float) -> None:
        clock.advance(seconds)
        if clock.t >= ny(2026, 12, 21, 17):
            svc.stop()
    svc._sleep = until_close
    reports: list[CycleReport] = []
    svc.on_cycle = reports.append
    svc.run_forever()
    hours = [r.started_at.astimezone(NEW_YORK).strftime("%H:%M:%S") for r in reports]
    assert hours == ["10:00:30", "11:00:30", "12:00:30", "13:00:30", "14:00:30", "15:00:30"]


def test_repeated_cycle_failures_reraise() -> None:
    clock = FakeClock(ny(2026, 12, 21, 9))
    svc = service(Provider(), clock, timeframe=TimeFrame.M15, max_consecutive_failures=2,
                  )
    svc.engine.check_exits = lambda: (_ for _ in ()).throw(RuntimeError("broker down"))  # type: ignore
    with pytest.raises(RuntimeError, match="broker down"):
        svc.run_forever()
    assert sum(a.kind == "cycle_error" for a in svc.engine.activity.recent(500)) == 2


def test_stop_from_another_thread() -> None:
    svc = service(Provider(), timeframe=TimeFrame.H1, max_sleep=0.05)
    svc.calendar = AlwaysOpen()
    svc.scheduler.calendar = svc.calendar
    th = threading.Thread(target=svc.run_forever)
    th.start()
    svc.stop()
    th.join(2)
    assert not th.is_alive()


def test_close_keeps_positions_unless_flatten() -> None:
    svc = service(Provider(), fetch_deadline=None)
    svc.run_cycle(now=ny(2026, 12, 21, 11))
    svc.close()
    assert len(svc.engine.broker.get_positions()) == 1
    svc.close(flatten=True)
    assert svc.engine.broker.get_positions() == []


def test_daily_history_covers_a_twelve_month_lookback() -> None:
    from trading_ai.core.models import TimeFrame
    from trading_ai.runtime.service import ServiceConfig
    from trading_ai.strategies.tsmom import TSMOMStrategy

    days = ServiceConfig(timeframe=TimeFrame.D1).bar_history().days
    trading_bars = days * 252 // 365
    assert trading_bars >= TSMOMStrategy().warmup_bars >= 252
    assert trading_bars >= 400   # the window backtest_report/arena hand the engine


def test_a_failing_accrual_does_not_stop_the_others():
    seen = []

    def broken(now):
        raise RuntimeError("feed down")

    service = TradingService.__new__(TradingService)
    service.accruals = (broken, seen.append)
    service._accrue(datetime(2026, 12, 21))

    assert seen == [datetime(2026, 12, 21)]


def test_intraday_history_matches_what_replays_use():
    hourly = ServiceConfig(timeframe=TimeFrame.H1)
    # 400 bars at 7 a session is 58 sessions, about 12 weeks plus holidays.
    assert hourly.bar_history().days >= 90
    assert hourly.bar_limit() == ServiceConfig(timeframe=TimeFrame.M1).bar_limit() == 400
    # Daily is unchanged, and a replay that sets its own window is not cut.
    assert ServiceConfig(timeframe=TimeFrame.D1).bar_limit() is None
    assert ServiceConfig(timeframe=TimeFrame.H1, history_days=800).bar_limit() is None


def test_history_limit_counts_only_regular_session_bars() -> None:
    # Alpaca also returns pre-market and after-hours bars: 16 hourly bars a day.
    days = pd.bdate_range("2026-01-05", periods=80)
    index = pd.DatetimeIndex([pd.Timestamp(f"{d.date()} {h:02d}:00", tz="America/New_York")
                              for d in days for h in range(4, 20)]).tz_convert("UTC")
    bars = pd.DataFrame({c: 100.0 for c in ("open", "high", "low", "close", "volume")},
                        index=index)
    seen: list[int] = []

    class _Engine:
        broker = object()

        def on_bar(self, sym, df):
            seen.append(len(df))

    class _Provider:
        def get_bars(self, *args, **kwargs):
            return bars

    now = index[-1].to_pydatetime() + timedelta(hours=2)
    config = ServiceConfig(timeframe=TimeFrame.H1, fetch_deadline=None, stale_guard=False)
    svc = TradingService(_Engine(), _Provider(), config=config, symbols=["AAPL"],
                         clock=lambda: now)
    svc._process_symbol("AAPL", now)
    assert seen == [400]
