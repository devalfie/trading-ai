"""Tests for the trading_ai.data package (no network)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from trading_ai.core.exceptions import DataError
from trading_ai.core.models import TimeFrame
from trading_ai.data import (
    CSVProvider,
    SyntheticProvider,
    YFinanceProvider,
    default_provider,
    detect_outliers,
    get_provider,
    normalize_ohlcv,
    resample_ohlcv,
)
from trading_ai.data.cache import MemoryCache


def _yahoo_frame(n: int = 30, start: str = "2024-01-02") -> pd.DataFrame:
    idx = pd.date_range(start, periods=n, freq="B", tz="America/New_York")
    close = np.linspace(100, 110, n)
    return pd.DataFrame(
        {"Open": close - 0.5, "High": close + 1, "Low": close - 1, "Close": close, "Volume": 1e6},
        index=idx,
    )


class TestNormalize:
    def test_columns_index_and_types(self):
        out = normalize_ohlcv(_yahoo_frame())
        assert list(out.columns) == ["open", "high", "low", "close", "volume"]
        assert str(out.index.tz) == "UTC"
        assert out.index.is_monotonic_increasing and out.index.is_unique

    def test_multiindex_columns_flattened(self):
        df = _yahoo_frame()
        df.columns = pd.MultiIndex.from_product([df.columns, ["AAPL"]])
        assert list(normalize_ohlcv(df).columns)[:4] == ["open", "high", "low", "close"]

    def test_drops_bad_rows_and_repairs_high_low(self):
        df = _yahoo_frame(5)
        df.iloc[1, df.columns.get_loc("Close")] = np.nan
        df.iloc[2, df.columns.get_loc("High")] = 1.0  # high below close
        out = normalize_ohlcv(df)
        assert len(out) == 4
        assert (out["high"] >= out[["open", "close"]].max(axis=1)).all()
        assert (out["low"] <= out[["open", "close"]].min(axis=1)).all()

    def test_dedupes_and_sorts(self):
        df = _yahoo_frame(5)
        df = pd.concat([df.iloc[::-1], df.iloc[[0]]])
        out = normalize_ohlcv(df)
        assert len(out) == 5 and out.index.is_monotonic_increasing

    def test_missing_columns_raise(self):
        with pytest.raises(DataError):
            normalize_ohlcv(pd.DataFrame({"close": [1.0]}, index=pd.date_range("2024", periods=1)))

    def test_outliers(self):
        df = normalize_ohlcv(_yahoo_frame(60))
        df.iloc[30, df.columns.get_loc("close")] *= 3
        assert detect_outliers(df).iloc[30]


class TestResample:
    def test_hourly_to_4h(self):
        idx = pd.date_range("2024-01-02", periods=8, freq="1h", tz="UTC")
        df = pd.DataFrame({"open": range(8), "high": range(1, 9), "low": range(8),
                           "close": range(8), "volume": 1.0}, index=idx, dtype=float)
        out = resample_ohlcv(df, TimeFrame.H4)
        assert len(out) == 2
        assert out["open"].iloc[0] == 0 and out["close"].iloc[0] == 3
        assert out["high"].iloc[0] == 4 and out["volume"].iloc[0] == 4


class TestYFinanceProvider:
    def test_get_bars_normalises_and_limits(self):
        with patch("yfinance.Ticker") as ticker:
            ticker.return_value.history.return_value = _yahoo_frame(30)
            p = YFinanceProvider(cache_ttl_seconds=0)
            df = p.get_bars("aapl", TimeFrame.D1, start=datetime(2024, 1, 1),
                            end=datetime(2024, 3, 1), limit=10)
        assert len(df) == 10
        assert list(df.columns) == ["open", "high", "low", "close", "volume"]
        ticker.assert_called_with("AAPL")

    def test_memory_cache_avoids_second_download(self):
        with patch("yfinance.Ticker") as ticker:
            ticker.return_value.history.return_value = _yahoo_frame(30)
            p = YFinanceProvider(cache_ttl_seconds=60)
            for _ in range(3):
                p.get_bars("AAPL", TimeFrame.D1, start=datetime(2024, 1, 1), end=datetime(2024, 3, 1))
        assert ticker.return_value.history.call_count == 1

    def test_empty_response_raises_data_error(self):
        with patch("yfinance.Ticker") as ticker:
            ticker.return_value.history.return_value = pd.DataFrame()
            with pytest.raises(DataError):
                YFinanceProvider(cache_ttl_seconds=0).get_bars(
                    "NOPE", TimeFrame.D1, start=datetime(2024, 1, 1), end=datetime(2024, 2, 1))

    def test_intraday_start_is_clamped(self):
        with patch("yfinance.Ticker") as ticker:
            idx = pd.date_range(end=datetime.now(timezone.utc), periods=50, freq="5min")
            frame = _yahoo_frame(50)
            frame.index = idx
            ticker.return_value.history.return_value = frame
            YFinanceProvider(cache_ttl_seconds=0).get_bars(
                "AAPL", TimeFrame.M5, start=datetime.now(timezone.utc) - timedelta(days=365))
            called_start = ticker.return_value.history.call_args.kwargs["start"]
        assert called_start > datetime.now(timezone.utc) - timedelta(days=61)

    def test_4h_is_resampled_from_1h(self):
        with patch("yfinance.Ticker") as ticker:
            now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
            frame = _yahoo_frame(16)
            frame.index = pd.date_range(end=now - timedelta(hours=1), periods=16, freq="1h")
            ticker.return_value.history.return_value = frame
            df = YFinanceProvider(cache_ttl_seconds=0).get_bars(
                "AAPL", TimeFrame.H4, start=now - timedelta(days=3))
            assert ticker.return_value.history.call_args.kwargs["interval"] == "1h"
        assert 4 <= len(df) <= 5

    def test_start_after_end_rejected(self):
        with pytest.raises(ValueError):
            YFinanceProvider().get_bars("AAPL", TimeFrame.D1, start=datetime(2025, 1, 1),
                                        end=datetime(2024, 1, 1))


class TestOtherProviders:
    def test_synthetic_is_deterministic_and_valid(self):
        p = SyntheticProvider()
        a = p.get_bars("AAPL", TimeFrame.D1, start=datetime(2022, 1, 1), end=datetime(2023, 1, 1))
        b = p.get_bars("AAPL", TimeFrame.D1, start=datetime(2022, 1, 1), end=datetime(2023, 1, 1))
        pd.testing.assert_frame_equal(a, b)
        assert 240 < len(a) < 270
        assert (a["high"] >= a["low"]).all() and (a["close"] > 0).all()

    def test_csv_provider(self, tmp_path):
        df = _yahoo_frame(20)
        df.index.name = "Date"
        df.to_csv(tmp_path / "AAPL_1d.csv")
        out = CSVProvider(tmp_path).get_bars("AAPL", TimeFrame.D1, start=datetime(2024, 1, 1),
                                             end=datetime(2024, 6, 1))
        assert len(out) == 20 and str(out.index.tz) == "UTC"

    def test_csv_missing_file(self, tmp_path):
        with pytest.raises(DataError):
            CSVProvider(tmp_path).get_bars("ZZZ", TimeFrame.D1, start=datetime(2024, 1, 1))

    def test_factories(self, monkeypatch):
        assert isinstance(get_provider("synthetic"), SyntheticProvider)
        with pytest.raises(ValueError):
            get_provider("nope")
        monkeypatch.setenv("TRADING_AI_DATA_PROVIDER", "synthetic")
        # yfinance-only kwargs are dropped instead of crashing
        assert isinstance(default_provider(cache_ttl_seconds=5, disk_cache=True), SyntheticProvider)
        monkeypatch.delenv("TRADING_AI_DATA_PROVIDER")
        assert isinstance(default_provider(), YFinanceProvider)


def test_memory_cache_ttl_zero_disables():
    c = MemoryCache(ttl_seconds=0)
    c.set("k", pd.DataFrame({"a": [1]}))
    assert c.get("k") is None
