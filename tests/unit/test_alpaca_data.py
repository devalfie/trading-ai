"""AlpacaDataProvider with fake alpaca-py clients (no network)."""

from __future__ import annotations

from datetime import datetime

import pandas as pd
import pytest

pytest.importorskip("alpaca")

from trading_ai.core.exceptions import ConfigurationError, DataError  # noqa: E402
from trading_ai.core.models import TimeFrame  # noqa: E402
from trading_ai.data import AlpacaDataProvider, default_provider  # noqa: E402
from trading_ai.data.providers.alpaca_provider import to_alpaca_crypto  # noqa: E402


def _barset(symbol: str, n: int = 10) -> pd.DataFrame:
    ts = pd.date_range("2024-01-02", periods=n, freq="D", tz="UTC")
    idx = pd.MultiIndex.from_product([[symbol], ts], names=["symbol", "timestamp"])
    return pd.DataFrame({"open": 10.0, "high": 11.0, "low": 9.0, "close": 10.5,
                         "volume": 100.0, "trade_count": 5, "vwap": 10.2}, index=idx)


class _Resp:
    def __init__(self, df):
        self.df = df


class FakeStock:
    def __init__(self, df):
        self.df, self.requests = df, []

    def get_stock_bars(self, req):
        self.requests.append(req)
        return _Resp(self.df)


class FakeCrypto:
    def __init__(self, df):
        self.df, self.requests = df, []

    def get_crypto_bars(self, req):
        self.requests.append(req)
        return _Resp(self.df)


def test_crypto_symbol_mapping():
    assert to_alpaca_crypto("BTC-USD") == "BTC/USD"
    assert to_alpaca_crypto("eth/usd") == "ETH/USD"
    assert to_alpaca_crypto("AAPL") is None
    assert to_alpaca_crypto("BRK-B") is None


def test_stock_bars_normalised_with_feed_and_adjustment():
    stock = FakeStock(_barset("AAPL"))
    p = AlpacaDataProvider(api_key="k", secret_key="s", data_feed="iex",
                           cache_ttl_seconds=0, stock_client=stock)
    df = p.get_bars("aapl", TimeFrame.D1, start=datetime(2024, 1, 1), end=datetime(2024, 2, 1))
    assert list(df.columns) == ["open", "high", "low", "close", "volume"]
    assert len(df) == 10 and str(df.index.tz) == "UTC"
    req = stock.requests[0]
    assert req.symbol_or_symbols == "AAPL"
    assert str(getattr(req.feed, "value", req.feed)) == "iex"
    assert str(getattr(req.adjustment, "value", req.adjustment)) == "all"


def test_crypto_routes_to_crypto_client():
    crypto = FakeCrypto(_barset("BTC/USD"))
    stock = FakeStock(_barset("X"))
    p = AlpacaDataProvider(cache_ttl_seconds=0, stock_client=stock, crypto_client=crypto)
    df = p.get_bars("BTC-USD", TimeFrame.H1, start=datetime(2024, 1, 1), end=datetime(2024, 2, 1))
    assert len(df) == 10
    assert crypto.requests[0].symbol_or_symbols == "BTC/USD"
    assert not stock.requests


def test_empty_and_errors_raise_data_error():
    p = AlpacaDataProvider(api_key="k", secret_key="s", cache_ttl_seconds=0,
                           stock_client=FakeStock(pd.DataFrame()))
    with pytest.raises(DataError):
        p.get_bars("AAPL", TimeFrame.D1, start=datetime(2024, 1, 1), end=datetime(2024, 2, 1))

    class Boom:
        def get_stock_bars(self, req):
            raise RuntimeError("403 forbidden")
    p2 = AlpacaDataProvider(api_key="k", secret_key="s", cache_ttl_seconds=0, stock_client=Boom())
    with pytest.raises(DataError):
        p2.get_bars("AAPL", TimeFrame.D1, start=datetime(2024, 1, 1), end=datetime(2024, 2, 1))


def test_stock_data_without_keys_is_a_config_error(monkeypatch):
    monkeypatch.delenv("ALPACA_API_KEY", raising=False)
    monkeypatch.delenv("ALPACA_SECRET_KEY", raising=False)
    with pytest.raises(ConfigurationError):
        AlpacaDataProvider(cache_ttl_seconds=0).get_bars(
            "AAPL", TimeFrame.D1, start=datetime(2024, 1, 1), end=datetime(2024, 2, 1))


def test_env_selects_alpaca(monkeypatch):
    monkeypatch.setenv("TRADING_AI_DATA_PROVIDER", "alpaca")
    assert isinstance(default_provider(cache_ttl_seconds=5, disk_cache=True), AlpacaDataProvider)


def test_the_free_feed_is_asked_for_when_none_is_set(monkeypatch):
    """Alpaca serves the paid feed by default, which a free account is refused."""
    monkeypatch.delenv("ALPACA_DATA_FEED", raising=False)
    assert AlpacaDataProvider(api_key="k", secret_key="s")._feed == "iex"
    monkeypatch.setenv("ALPACA_DATA_FEED", "")
    assert AlpacaDataProvider(api_key="k", secret_key="s")._feed == "iex"
    monkeypatch.setenv("ALPACA_DATA_FEED", "SIP")
    assert AlpacaDataProvider(api_key="k", secret_key="s")._feed == "sip"
