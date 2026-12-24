"""The second price source: used only on failure, and only when it agrees."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from tests.unit.test_runtime_service import CAL, ny
from trading_ai.core.exceptions import DataError
from trading_ai.core.models import TimeFrame
from trading_ai.data.backup_feed import BackupProvider, with_backup

NOW = ny(2026, 12, 21, 15, 50)      # Monday, at decision time


def daily(last: int, scale: float = 1.0, volume: float = 1e6) -> pd.DataFrame:
    idx = pd.bdate_range(end=f"2026-12-{last}", periods=40, tz="UTC") + pd.Timedelta(hours=5)
    ages = (idx - pd.Timestamp("2026-01-01", tz="UTC")).days
    close = pd.Series(ages, index=idx, dtype=float)     # same date, same price
    close = close * scale
    return pd.DataFrame({"open": close, "high": close, "low": close, "close": close,
                         "volume": volume}, index=idx)


class Source:
    def __init__(self, df: pd.DataFrame | None, name: str = "yfinance") -> None:
        self.df, self.name, self.calls = df, name, 0

    def get_bars(self, symbol: str, tf: TimeFrame, start: datetime,
                 end: datetime | None = None, limit: int | None = None) -> pd.DataFrame:
        self.calls += 1
        if self.df is None:
            raise DataError("down")
        return self.df


class Rig:
    def __init__(self, tmp_path: Path, main: Source, other: Source) -> None:
        self.main, self.other, self.said = main, other, []  # type: ignore[var-annotated]
        self.path = tmp_path / "ref"
        self.provider = self.build()

    def build(self) -> BackupProvider:
        return BackupProvider(self.main, self.other, self.record, store=self.path,
                              calendar=CAL, clock=lambda: NOW)

    def record(self, kind: str, message: str, **kw: Any) -> None:
        self.said.append((kind, message))

    def get(self) -> pd.DataFrame:
        return self.provider.get_bars("AAPL", TimeFrame.D1, NOW - timedelta(days=90), NOW)


def test_backup_is_not_asked_while_the_main_source_works(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Source(daily(21)), Source(daily(21)))
    assert rig.get().equals(daily(21))
    assert rig.other.calls == 0 and rig.said == []


def test_outage_uses_the_backup_for_the_new_day_only_and_says_so(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Source(daily(21)), Source(daily(21, 1.001, volume=2e4)))
    rig.get()                                       # a good day, remembered
    rig.main.df = None
    rig.provider = rig.build()                      # even after a restart
    df = rig.get()
    assert df.index[-1].day == 21
    assert df["close"].iloc[-1] == pytest.approx(daily(21)["close"].iloc[-1] * 1.001)     # backup's new day
    assert df["close"].iloc[-2] == pytest.approx(daily(21)["close"].iloc[-2])             # main source's history
    assert df["volume"].iloc[-1] == pytest.approx(1e6)            # scaled from IEX
    rig.get()
    assert [k for k, _ in rig.said] == ["backup_data"]
    rig.main.df = daily(21)
    rig.get()
    assert "back on the main" in rig.said[-1][1]


def test_missing_day_is_filled_from_the_backup(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Source(daily(18)), Source(daily(21)))
    assert rig.get().index[-1].day == 21


@pytest.mark.parametrize("other", [daily(21, 0.5), daily(21, 1.03), None])
def test_disagreement_or_failure_leaves_the_engine_without_prices(tmp_path: Path, other) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(tmp_path, Source(daily(21)), Source(other))
    rig.get()
    rig.main.df = None
    with pytest.raises(DataError):
        rig.get()
    with pytest.raises(DataError):
        rig.get()
    assert len(rig.said) == 1 and "not used" in rig.said[0][1]


def test_nothing_to_compare_with_is_not_trusted(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Source(None), Source(daily(21)))
    with pytest.raises(DataError):
        rig.get()
    assert rig.other.calls == 0


def test_hanging_main_source_still_reaches_the_backup(tmp_path: Path) -> None:
    import threading

    release = threading.Event()

    class Hangs(Source):
        def get_bars(self, *a: Any, **k: Any) -> pd.DataFrame:
            if self.df is None:
                release.wait(5)
            return super().get_bars(*a, **k)

    rig = Rig(tmp_path, Hangs(daily(21)), Source(daily(21)))
    rig.provider._timeout = 0.2
    rig.get()
    rig.main.df = None
    assert rig.get().index[-1].day == 21
    release.set()


def test_no_keys_means_no_backup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALPACA_API_KEY", raising=False)
    main = Source(daily(21))
    assert with_backup(main) is main


def test_keys_put_the_backup_behind_yahoo_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "s")
    assert isinstance(with_backup(Source(daily(21))), BackupProvider)
    made_up = Source(daily(21), name="synthetic")
    assert with_backup(made_up) is made_up


def test_phone_is_told() -> None:
    from types import SimpleNamespace

    from trading_ai.notify.subscriber import NotifyingSubscriber

    item = SimpleNamespace(kind="backup_data", level="warning", symbol="AAPL",
                           message="AAPL: backup in use", data={}, id="1", timestamp=None)
    alert = NotifyingSubscriber(None).to_alert(item)  # type: ignore[arg-type]
    assert alert is not None and alert.title == "Backup price source: AAPL"


def test_history_from_a_behind_answer_is_kept_for_a_full_outage(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Source(daily(18)), Source(daily(21)))   # first fetch lacks a day
    rig.get()
    rig.main.df = None
    rig.provider = rig.build()
    assert rig.get().index[-1].day == 21
