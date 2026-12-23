"""
trading_ai.data.providers.alpaca_provider
=========================================
Market data from Alpaca (``alpaca-py``): real-time-capable US stock bars
(``StockHistoricalDataClient``) and crypto bars (``CryptoHistoricalDataClient``).

Why: Yahoo data is delayed and unofficial. Alpaca data is what the Alpaca
broker actually trades on, so signals and fills line up.

Select it with ``TRADING_AI_DATA_PROVIDER=alpaca``. Environment:

  ALPACA_API_KEY / ALPACA_SECRET_KEY : required for stocks (crypto needs none)
  ALPACA_DATA_FEED                   : "iex" (free plan, default) or "sip" (paid)

Crypto symbols may be written ``BTC/USD`` or Yahoo-style ``BTC-USD``.
Install with ``pip install -e ".[alpaca]"``.
"""

from __future__ import annotations

import os
import re
from datetime import datetime
from typing import Any

import pandas as pd

from trading_ai.core.exceptions import ConfigurationError, DataError
from trading_ai.core.models import TimeFrame
from trading_ai.data.providers.base import DataProvider

_CRYPTO_RE = re.compile(r"^([A-Z0-9]{2,10})[-/](USD|USDT|USDC|BTC|EUR)$")


def to_alpaca_crypto(symbol: str) -> str | None:
    """``BTC-USD`` / ``BTC/USD`` → ``BTC/USD``; None if it isn't a crypto pair."""
    m = _CRYPTO_RE.match(symbol.upper())
    return f"{m.group(1)}/{m.group(2)}" if m else None


class AlpacaDataProvider(DataProvider):
    name = "alpaca"

    def __init__(
        self,
        api_key: str | None = None,
        secret_key: str | None = None,
        data_feed: str | None = None,
        cache_ttl_seconds: float = 30.0,
        stock_client: Any | None = None,
        crypto_client: Any | None = None,
    ) -> None:
        super().__init__(cache_ttl_seconds=cache_ttl_seconds)
        self._api_key = api_key or os.environ.get("ALPACA_API_KEY", "")
        self._secret_key = secret_key or os.environ.get("ALPACA_SECRET_KEY", "")
        feed = (data_feed or os.environ.get("ALPACA_DATA_FEED", "")).strip().lower()
        # Unset means IEX: left to Alpaca it is SIP, which a free account is refused.
        self._feed = feed or "iex"
        self._stock = stock_client
        self._crypto = crypto_client

    # ── clients (lazy) ───────────────────────────────────────

    def _stock_client(self) -> Any:
        if self._stock is None:
            if not (self._api_key and self._secret_key):
                raise ConfigurationError(
                    "Alpaca stock data needs ALPACA_API_KEY and ALPACA_SECRET_KEY")
            try:
                from alpaca.data.historical import StockHistoricalDataClient
            except ImportError as exc:
                raise ConfigurationError('alpaca-py not installed: pip install -e ".[alpaca]"') from exc
            self._stock = StockHistoricalDataClient(api_key=self._api_key, secret_key=self._secret_key)
        return self._stock

    def _crypto_client(self) -> Any:
        if self._crypto is None:
            try:
                from alpaca.data.historical import CryptoHistoricalDataClient
            except ImportError as exc:
                raise ConfigurationError('alpaca-py not installed: pip install -e ".[alpaca]"') from exc
            kwargs: dict[str, Any] = ({"api_key": self._api_key, "secret_key": self._secret_key}
                      if self._api_key and self._secret_key else {})
            self._crypto = CryptoHistoricalDataClient(**kwargs)
        return self._crypto

    @staticmethod
    def _timeframe(tf: TimeFrame) -> Any:
        from alpaca.data.timeframe import TimeFrame as AlpacaTimeFrame
        from alpaca.data.timeframe import TimeFrameUnit as U

        amount, unit = {
            TimeFrame.M1: (1, U.Minute), TimeFrame.M5: (5, U.Minute),
            TimeFrame.M15: (15, U.Minute), TimeFrame.M30: (30, U.Minute),
            TimeFrame.H1: (1, U.Hour), TimeFrame.H4: (4, U.Hour),
            TimeFrame.D1: (1, U.Day), TimeFrame.W1: (1, U.Week), TimeFrame.MN1: (1, U.Month),
        }[tf]
        return AlpacaTimeFrame(amount, unit)

    # ── DataProvider hook ────────────────────────────────────

    def _fetch(
        self, symbol: str, timeframe: TimeFrame, start: datetime, end: datetime
    ) -> pd.DataFrame:
        crypto = to_alpaca_crypto(symbol)
        try:
            if crypto:
                from alpaca.data.requests import CryptoBarsRequest

                req = CryptoBarsRequest(symbol_or_symbols=crypto, timeframe=self._timeframe(timeframe),
                                        start=start, end=end)
                bars = self._crypto_client().get_crypto_bars(req).df
                key = crypto
            else:
                from alpaca.data.enums import Adjustment
                from alpaca.data.requests import StockBarsRequest

                params: dict[str, Any] = {
                    "symbol_or_symbols": symbol, "timeframe": self._timeframe(timeframe),
                    "start": start, "end": end, "adjustment": Adjustment.ALL,
                }
                if self._feed:
                    params["feed"] = self._feed
                bars = self._stock_client().get_stock_bars(StockBarsRequest(**params)).df
                key = symbol
        except ConfigurationError:
            raise
        except Exception as exc:
            raise DataError(f"Alpaca data request failed: {exc}", {"symbol": symbol}) from exc

        if bars is None or bars.empty:
            raise DataError("Alpaca returned no bars — check symbol, feed and dates",
                            {"symbol": symbol, "feed": self._feed})
        if isinstance(bars.index, pd.MultiIndex):           # (symbol, timestamp)
            level0 = bars.index.get_level_values(0)
            bars = bars.xs(key if key in level0 else level0[0], level=0)
        return bars
