"""A market-data provider that serves a historical tape up to the simulated "now"."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pandas as pd


class TapeProvider:
    """
    ``get_bars(symbol, timeframe, start, end)`` over in-memory bars, so
    :class:`~trading_ai.runtime.service.TradingService` fetches history exactly
    as it does from a live provider, but never past the simulated time.

    ``max_bars`` trims each answer to the newest N bars (``None`` = no trim).
    """

    def __init__(self, tape: dict[str, pd.DataFrame], max_bars: int | None = None) -> None:
        self._tape = {sym: _utc_index(df) for sym, df in tape.items()}
        self._max = max_bars

    @property
    def tape(self) -> dict[str, pd.DataFrame]:
        """The full normalised tape (UTC index, sorted), without the ``max_bars`` trim."""
        return dict(self._tape)

    def get_bars(self, symbol: str, timeframe: Any = None, start: datetime | None = None,
                 end: datetime | None = None, limit: int | None = None) -> pd.DataFrame:
        df = self._tape.get(symbol)
        if df is None:
            return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
        out = df.loc[_ts(start):_ts(end)]
        cap = min(x for x in (self._max, limit) if x) if (self._max or limit) else None
        return out.iloc[-cap:] if cap else out


def _ts(value: datetime | None) -> pd.Timestamp | None:
    if value is None:
        return None
    ts = pd.Timestamp(value)
    return ts.tz_localize(UTC) if ts.tzinfo is None else ts.tz_convert(UTC)


def _utc_index(df: pd.DataFrame) -> pd.DataFrame:
    if isinstance(df.index, pd.DatetimeIndex) and df.index.tz is None:
        df = df.tz_localize(UTC)
    return df.sort_index()
