"""
trading_ai.data.providers.synthetic_provider
============================================
Deterministic offline data (GBM with regime switches and volatility
clustering). Used for demos without network, CI, and strategy smoke tests.
Never use its output to judge a strategy's real-world edge.
"""

from __future__ import annotations

import zlib
from datetime import datetime

import numpy as np
import pandas as pd

from trading_ai.core.models import TimeFrame
from trading_ai.data.providers.base import DataProvider
from trading_ai.data.resample import PANDAS_RULE


class SyntheticProvider(DataProvider):
    name = "synthetic"

    def __init__(
        self,
        start_price: float = 100.0,
        annual_drift: float = 0.08,
        annual_vol: float = 0.25,
        seed: int | None = None,
        cache_ttl_seconds: float = 0.0,
    ) -> None:
        super().__init__(cache_ttl_seconds=cache_ttl_seconds)
        self.start_price = start_price
        self.annual_drift = annual_drift
        self.annual_vol = annual_vol
        self.seed = seed

    def _fetch(
        self, symbol: str, timeframe: TimeFrame, start: datetime, end: datetime
    ) -> pd.DataFrame:
        freq = "B" if timeframe == TimeFrame.D1 else PANDAS_RULE[timeframe]
        idx = pd.date_range(start, end, freq=freq, tz="UTC")
        n = len(idx)
        if n == 0:
            return pd.DataFrame()

        seed = self.seed if self.seed is not None else zlib.crc32(symbol.encode())
        rng = np.random.default_rng(seed)
        dt = timeframe.seconds / (252 * 86400) if timeframe != TimeFrame.D1 else 1 / 252

        # Two-state regime (calm/turbulent) + GARCH-like vol clustering.
        regime = np.zeros(n, dtype=int)
        for i in range(1, n):
            stay = 0.98 if regime[i - 1] == 0 else 0.93
            regime[i] = regime[i - 1] if rng.random() < stay else 1 - regime[i - 1]
        vol = np.where(regime == 0, self.annual_vol, self.annual_vol * 2.2) * np.sqrt(dt)
        drift = np.where(regime == 0, self.annual_drift, -self.annual_drift * 1.5) * dt
        shocks = rng.standard_t(df=5, size=n) / np.sqrt(5 / 3)
        rets = drift - 0.5 * vol**2 + vol * shocks

        close = self.start_price * np.exp(np.cumsum(rets))
        open_ = np.concatenate([[self.start_price], close[:-1]]) * (1 + rng.normal(0, vol * 0.1))
        span = np.abs(rng.normal(0, vol * 0.6, n))
        high = np.maximum(open_, close) * (1 + span)
        low = np.minimum(open_, close) * (1 - span)
        volume = rng.lognormal(13.5, 0.4, n) * (1 + 2 * np.abs(shocks))

        return pd.DataFrame(
            {"open": open_, "high": high, "low": low, "close": close, "volume": volume}, index=idx
        )
