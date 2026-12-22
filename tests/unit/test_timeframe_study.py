"""The timeframe study harness: bar building, the slow filter and cost charging."""

import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import timeframe_report as report  # noqa: E402
import timeframe_study as study  # noqa: E402


def _bars(index: pd.DatetimeIndex, close: list[float]) -> pd.DataFrame:
    return pd.DataFrame({"open": close, "high": close, "low": close, "close": close,
                         "volume": 1.0}, index=index)


def test_hourly_buckets_follow_the_clock_like_the_live_scheduler(tmp_path):
    index = pd.date_range("2019-03-04 14:30", periods=90, freq="min", tz="UTC")
    _bars(index, [float(i) for i in range(90)]).to_pickle(tmp_path / "X_1m.pkl")
    out = study.load(tmp_path, "X", "60m", "2019-03-04", "2019-03-04")
    assert [t.strftime("%H:%M") for t in out.index] == ["14:00", "15:00"]
    assert out.close.tolist() == [29.0, 89.0]


def test_daily_filter_never_sees_the_day_it_is_used_on(tmp_path):
    index = pd.date_range("2019-01-01", periods=60, freq="D", tz="UTC")
    close = [100.0] * 59 + [500.0]          # the jump happens on the last day
    _bars(index, close).to_pickle(tmp_path / "X_1d.pkl")
    assert not study.daily_gate(tmp_path, "X", "sma50").iloc[-1]


def test_costs_are_charged_on_both_sides():
    index = pd.date_range("2019-01-02 15:00", periods=3, freq="h", tz="UTC")
    fills = pd.DataFrame([
        {"time": index[0], "symbol": "X", "side": "buy", "quantity": 10.0, "status": "filled",
         "price": 100.0, "notes": "", "commission": 0.0},
        {"time": index[1], "symbol": "X", "side": "sell", "quantity": 10.0, "status": "filled",
         "price": 110.0, "notes": "", "commission": 0.0}])
    run = {"equity": pd.Series([study.CAPITAL, study.CAPITAL + 100, study.CAPITAL + 100],
                               index=index),
           "fills": fills, "symbols": ["X"], "start": "2019-01-01", "end": "2022-12-31"}
    book = report.Book([run], 2019)
    assert book.equity(0.0).iloc[-1] == pytest.approx(study.CAPITAL + 100)
    assert book.equity(10.0).iloc[-1] == pytest.approx(study.CAPITAL + 100 - 1.0 - 1.1)
