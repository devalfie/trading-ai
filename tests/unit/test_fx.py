"""The approximate pound figure: shown with a recent rate, gone without one."""

from __future__ import annotations

from datetime import date
from typing import Any

import pandas as pd
import pytest

from trading_ai.data import fx


class Feed:
    def __init__(self, closes: dict[str, float] | None) -> None:
        self.closes = closes
        self.calls = 0

    def get_bars(self, *args: Any, **kwargs: Any) -> pd.DataFrame:
        self.calls += 1
        if self.closes is None:
            raise OSError("offline")
        return pd.DataFrame({"close": list(self.closes.values())},
                            index=pd.to_datetime(list(self.closes)))


def rate(feed: Feed, today: date, now: list[float]) -> fx.PoundRate:
    return fx.PoundRate(feed, today=lambda: today, clock=lambda: now[0], background=False)


def test_latest_close_with_its_date() -> None:
    found = rate(Feed({"2026-12-22": 1.25, "2026-12-23": 1.27}), date(2026, 12, 23),
                 [0.0]).current()
    assert found == fx.Rate(1.27, date(2026, 12, 23))
    assert found.pounds(127.0) == pytest.approx(100.0)


@pytest.mark.parametrize("closes", [None, {}, {"2026-12-10": 1.27}, {"2026-12-23": 101.5}])
def test_no_recent_believable_rate_means_none(closes: dict[str, float] | None) -> None:
    assert rate(Feed(closes), date(2026, 12, 23), [0.0]).current() is None


def test_a_kept_rate_expires_when_downloads_stop() -> None:
    feed, now = Feed({"2026-12-23": 1.27}), [0.0]
    today = [date(2026, 12, 23)]
    pounds = fx.PoundRate(feed, today=lambda: today[0], clock=lambda: now[0], background=False)
    assert pounds.current() is not None
    assert pounds.current() is not None and feed.calls == 1       # cached
    feed.closes, now[0], today[0] = None, 4000.0, date(2026, 12, 26)
    assert pounds.current() is not None                           # still recent
    now[0], today[0] = 8000.0, date(2026, 12, 28)
    assert pounds.current() is None


def test_no_rate_source_with_invented_prices(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRADING_AI_DATA_PROVIDER", "synthetic")
    assert fx.pound_rate_from_env() is None
