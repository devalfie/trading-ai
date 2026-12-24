"""A feed that has no price for the day being decided must not be traded on."""

from __future__ import annotations

from datetime import timedelta

import pandas as pd

from tests.unit.test_runtime_service import Provider, bars, ny, service
from trading_ai.core.models import TimeFrame


class Ends(Provider):
    """Daily bars whose newest one is stamped ``last`` (New York midnight)."""

    def __init__(self, *last: int) -> None:
        super().__init__()
        self.last = ny(*last, 0)

    def get_bars(self, symbol, tf, start, end):  # type: ignore[no-untyped-def]
        df = bars(self.last, n=30, tf=tf)
        return df[df.index.day_of_week < 5] if tf is TimeFrame.D1 else df


def _run(last: tuple[int, int, int], now: tuple[int, ...]):  # type: ignore[no-untyped-def]
    svc = service(Ends(*last), fetch_deadline=None)
    return svc, svc.run_cycle(["AAPL"], now=ny(*now)).results[0]


# Monday 21 December 2026; decisions are taken shortly before the 16:00 close.
def test_todays_bar_missing_at_decision_time_is_not_traded() -> None:
    svc, result = _run((2026, 12, 18), (2026, 12, 21, 15, 50))
    assert result.status == "stale" and result.no_data      # no_data: retried today
    assert "2026-12-21" in (result.detail or "")
    assert svc.engine.broker.get_positions() == []


def test_todays_bar_present_is_traded() -> None:
    _, result = _run((2026, 12, 21), (2026, 12, 21, 15, 50))
    assert result.status == "signal"


def test_before_decision_time_the_previous_session_is_enough() -> None:
    _, result = _run((2026, 12, 18), (2026, 12, 21, 11))
    assert result.status == "signal"


def test_previous_session_missing_is_not_traded() -> None:
    _, result = _run((2026, 12, 14), (2026, 12, 16, 11))     # no Tuesday bar
    assert result.status == "stale"


def test_holiday_needs_no_bar() -> None:
    # Saturday after Christmas: the 24th is the last session, the 25th is closed.
    from tests.unit.test_runtime_service import CAL
    from trading_ai.data.freshness import missing_session

    df = bars(ny(2026, 12, 24, 0), n=5)
    assert missing_session(df, "AAPL", ny(2026, 12, 26, 12), TimeFrame.D1, CAL,
                           timedelta(minutes=15)) is None
    assert missing_session(df.iloc[:-1], "AAPL", ny(2026, 12, 26, 12), TimeFrame.D1, CAL,
                           timedelta(minutes=15)) == pd.Timestamp("2026-12-24").date()


def test_crypto_and_intraday_are_left_to_the_age_check() -> None:
    from tests.unit.test_runtime_service import CAL
    from trading_ai.data.freshness import missing_session

    df = bars(ny(2026, 12, 1, 0))
    lead = timedelta(minutes=15)
    assert missing_session(df, "BTC-USD", ny(2026, 12, 21, 12), TimeFrame.D1, CAL, lead) is None
    assert missing_session(df, "AAPL", ny(2026, 12, 21, 12), TimeFrame.H1, CAL, lead) is None
