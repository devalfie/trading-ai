"""
trading_ai.data.resample
========================
Aggregate OHLCV bars to a coarser timeframe (e.g. 1h → 4h, which Yahoo
does not serve natively).
"""

from __future__ import annotations

import pandas as pd

from trading_ai.core.models import TimeFrame

PANDAS_RULE: dict[TimeFrame, str] = {
    TimeFrame.M1: "1min",
    TimeFrame.M5: "5min",
    TimeFrame.M15: "15min",
    TimeFrame.M30: "30min",
    TimeFrame.H1: "1h",
    TimeFrame.H4: "4h",
    TimeFrame.D1: "1D",
    TimeFrame.W1: "W-FRI",
    TimeFrame.MN1: "ME",
}

_AGG = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}


def resample_ohlcv(df: pd.DataFrame, timeframe: TimeFrame) -> pd.DataFrame:
    """Resample to ``timeframe``; bars are labelled by their left edge."""
    if df.empty:
        return df
    rule = PANDAS_RULE[timeframe]
    kwargs: dict[str, str] = {}
    if timeframe not in (TimeFrame.W1, TimeFrame.MN1):
        kwargs = {"label": "left", "closed": "left"}
    out = df.resample(rule, **kwargs).agg(_AGG)
    return out.dropna(subset=["open", "close"])
