"""
trading_ai.data.providers.yfinance_provider
===========================================
Free market data from Yahoo Finance (stocks, ETFs, crypto ``BTC-USD``,
forex ``EURUSD=X``, futures ``ES=F``, indices ``^GSPC``).

Notes on Yahoo's limits (enforced here so callers get data instead of errors):

* 1m bars: only the last ~30 days, max 7 days per request (we chunk).
* 5m–30m bars: only the last 60 days.
* 1h bars: only the last 730 days.
* 4h bars are not served — we fetch 1h and resample.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pandas as pd
from loguru import logger
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from trading_ai.core.exceptions import DataError
from trading_ai.core.models import TimeFrame
from trading_ai.data.cache import ParquetCache
from trading_ai.data.providers.base import DataProvider
from trading_ai.data.resample import resample_ohlcv

_INTERVAL: dict[TimeFrame, str] = {
    TimeFrame.M1: "1m",
    TimeFrame.M5: "5m",
    TimeFrame.M15: "15m",
    TimeFrame.M30: "30m",
    TimeFrame.H1: "1h",
    TimeFrame.H4: "1h",  # resampled
    TimeFrame.D1: "1d",
    TimeFrame.W1: "1wk",
    TimeFrame.MN1: "1mo",
}

# Max history Yahoo will serve, measured back from *now*.
_MAX_LOOKBACK: dict[str, timedelta] = {
    "1m": timedelta(days=29),
    "5m": timedelta(days=59),
    "15m": timedelta(days=59),
    "30m": timedelta(days=59),
    "1h": timedelta(days=729),
}
_MAX_CHUNK: dict[str, timedelta] = {"1m": timedelta(days=7)}


class _TransientError(Exception):
    """Retryable network/vendor failure."""


class YFinanceProvider(DataProvider):
    """
    Parameters
    ----------
    cache_ttl_seconds : in-memory cache lifetime (0 disables).
    disk_cache        : also persist daily+ history to ``data/cache`` as parquet.
    auto_adjust       : split/dividend-adjusted prices (recommended for research).
    """

    name = "yfinance"

    def __init__(
        self,
        cache_ttl_seconds: float = 60.0,
        disk_cache: bool = False,
        auto_adjust: bool = True,
        cache_dir: str = "data/cache",
    ) -> None:
        super().__init__(cache_ttl_seconds=cache_ttl_seconds)
        self.auto_adjust = auto_adjust
        self._disk = ParquetCache(cache_dir) if disk_cache else None

    # ── DataProvider hook ────────────────────────────────────

    def _fetch(
        self, symbol: str, timeframe: TimeFrame, start: datetime, end: datetime
    ) -> pd.DataFrame:
        interval = _INTERVAL[timeframe]
        start = self._clamp_start(interval, start, symbol)

        disk_key = f"yf|{symbol}|{interval}|{start:%Y%m%d}|{end:%Y%m%d}|{self.auto_adjust}"
        use_disk = self._disk is not None and interval in ("1d", "1wk", "1mo")
        if use_disk:
            cached = self._disk.get(disk_key)  # type: ignore[union-attr]
            if cached is not None:
                return cached

        chunk = _MAX_CHUNK.get(interval)
        if chunk is None:
            df = self._download(symbol, interval, start, end)
        else:
            parts, cur = [], start
            while cur < end:
                nxt = min(cur + chunk, end)
                parts.append(self._download(symbol, interval, cur, nxt))
                cur = nxt
            df = pd.concat([p for p in parts if not p.empty]) if any(not p.empty for p in parts) else pd.DataFrame()

        if df.empty:
            raise DataError(
                "Yahoo Finance returned no data — check the symbol and date range",
                {"symbol": symbol, "interval": interval},
            )

        if timeframe == TimeFrame.H4:
            from trading_ai.data.validation import normalize_ohlcv

            df = resample_ohlcv(normalize_ohlcv(df, symbol), TimeFrame.H4)

        if use_disk:
            self._disk.set(disk_key, df)  # type: ignore[union-attr]
        return df

    # ── internals ────────────────────────────────────────────

    @staticmethod
    def _clamp_start(interval: str, start: datetime, symbol: str) -> datetime:
        max_back = _MAX_LOOKBACK.get(interval)
        if max_back is None:
            return start
        earliest = datetime.now(timezone.utc) - max_back
        if start < earliest:
            logger.debug(
                f"{symbol}: Yahoo only serves {interval} bars for the last "
                f"{max_back.days} days — start moved to {earliest:%Y-%m-%d}"
            )
            return earliest
        return start

    @retry(
        retry=retry_if_exception_type(_TransientError),
        stop=stop_after_attempt(3),
        wait=wait_exponential(min=1, max=8),
        reraise=True,
    )
    def _download(self, symbol: str, interval: str, start: datetime, end: datetime) -> pd.DataFrame:
        try:
            import yfinance as yf
        except ImportError as exc:  # pragma: no cover - dependency is required
            raise DataError("yfinance is not installed: pip install yfinance") from exc

        try:
            df = yf.Ticker(symbol).history(
                start=start,
                end=end + timedelta(days=1) if interval in ("1d", "1wk", "1mo") else end,
                interval=interval,
                auto_adjust=self.auto_adjust,
                actions=False,
                raise_errors=True,
            )
        except Exception as exc:
            msg = str(exc).lower()
            if any(s in msg for s in ("delisted", "no data", "not found", "invalid", "no timezone")):
                raise DataError(f"Yahoo Finance: {exc}", {"symbol": symbol}) from exc
            raise _TransientError(str(exc)) from exc
        return df if df is not None else pd.DataFrame()
