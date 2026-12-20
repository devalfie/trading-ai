"""runtime.calendar: NYSE hours/holidays, crypto 24/7, bundled table vs exchange_calendars."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from trading_ai.runtime.calendar import (
    NEW_YORK,
    TABLE_YEARS,
    AlwaysOpen,
    MarketCalendar,
    NyseTable,
    Venue,
    venue_for,
)


def ny(y: int, m: int, d: int, hh: int, mm: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=NEW_YORK).astimezone(UTC)


@pytest.fixture(params=["exchange_calendars", "table"])
def cal(request: pytest.FixtureRequest) -> MarketCalendar:
    if request.param == "table":
        return MarketCalendar(nyse=NyseTable())
    pytest.importorskip("exchange_calendars")
    return MarketCalendar()


@pytest.mark.parametrize("sym,venue", [
    ("AAPL", Venue.NYSE), ("SPY", Venue.NYSE), ("BRK-B", Venue.NYSE),
    ("BTC-USD", Venue.CRYPTO), ("eth/usd", Venue.CRYPTO), ("SOL-USDT", Venue.CRYPTO),
])
def test_venue_for(sym: str, venue: Venue) -> None:
    assert venue_for(sym) is venue


def test_venue_override() -> None:
    assert MarketCalendar(nyse=NyseTable(), overrides={"xyz-usd": Venue.NYSE}).venue("XYZ-USD") \
        is Venue.NYSE


def test_equities_closed_on_christmas_saturday_and_after_close(cal: MarketCalendar) -> None:
    assert not cal.is_open("AAPL", ny(2026, 12, 25, 11))          # Christmas
    assert not cal.is_open("AAPL", ny(2026, 12, 19, 11))          # Saturday
    assert cal.is_open("AAPL", ny(2026, 12, 21, 15, 59))
    assert not cal.is_open("AAPL", ny(2026, 12, 21, 16, 0))       # close is exclusive
    assert not cal.is_open("AAPL", ny(2026, 12, 21, 9, 29))
    assert cal.is_open("AAPL", ny(2026, 12, 21, 9, 30))


def test_half_day(cal: MarketCalendar) -> None:
    assert cal.is_open("AAPL", ny(2026, 12, 24, 12, 59))
    assert not cal.is_open("AAPL", ny(2026, 12, 24, 13, 0))


def test_crypto_always_open(cal: MarketCalendar) -> None:
    assert cal.is_open("BTC-USD", ny(2026, 12, 20, 3))            # Sunday night
    assert cal.is_open("BTC-USD", ny(2026, 12, 25, 12))


def test_next_open_skips_weekend_and_holiday(cal: MarketCalendar) -> None:
    assert cal.next_open("AAPL", ny(2026, 12, 24, 14)) == ny(2026, 12, 28, 9, 30)
    at = ny(2026, 12, 21, 10)
    assert cal.next_open("AAPL", at) == at


def test_naive_time_rejected(cal: MarketCalendar) -> None:
    with pytest.raises(ValueError):
        cal.is_open("AAPL", datetime(2026, 12, 21, 15))


def test_always_open() -> None:
    assert AlwaysOpen().is_open("AAPL", ny(2026, 12, 25, 3))


def test_bundled_table_matches_exchange_calendars() -> None:
    """The fallback must agree with exchange_calendars on every day it covers."""
    pytest.importorskip("exchange_calendars")
    from trading_ai.runtime.calendar import NyseExchangeCalendars
    xc, table = NyseExchangeCalendars(), NyseTable()
    day = date(TABLE_YEARS.start, 1, 1)
    end = min(date(TABLE_YEARS.stop, 1, 1), xc._last + timedelta(days=1))
    checked = 0
    while day < end:
        assert table.session(day) == xc.session(day), day
        day += timedelta(days=1)
        checked += 1
    assert checked > 300
