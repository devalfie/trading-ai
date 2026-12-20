"""
trading_ai.data.validation
==========================
Normalise and sanity-check OHLCV frames so every downstream consumer
(indicators, models, backtester, engine) can rely on one contract:

* index   : tz-aware UTC ``DatetimeIndex``, strictly increasing, unique
* columns : ``open, high, low, close, volume`` (lower-case, float64)
* rows    : no NaN prices, no non-positive prices, ``low <= open/close <= high``
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from loguru import logger

from trading_ai.core.exceptions import DataError

OHLCV_COLUMNS: tuple[str, ...] = ("open", "high", "low", "close", "volume")

_ALIASES = {
    "o": "open", "h": "high", "l": "low", "c": "close", "v": "volume",
    "adj close": "adj_close", "adj_close": "adj_close", "vol": "volume",
}


def normalize_ohlcv(df: pd.DataFrame, symbol: str = "") -> pd.DataFrame:
    """
    Return a cleaned copy of ``df`` that satisfies the OHLCV contract.

    Raises ``DataError`` if required columns are missing. Rows that cannot be
    repaired (NaN or non-positive prices) are dropped and logged.
    """
    if df is None or df.empty:
        return empty_ohlcv()

    out = df.copy()

    # yfinance >= 0.2.48 can return (field, ticker) MultiIndex columns.
    if isinstance(out.columns, pd.MultiIndex):
        out.columns = out.columns.get_level_values(0)

    out.columns = [_ALIASES.get(str(c).strip().lower(), str(c).strip().lower()) for c in out.columns]
    out = out.loc[:, ~pd.Index(out.columns).duplicated()]

    missing = [c for c in ("open", "high", "low", "close") if c not in out.columns]
    if missing:
        raise DataError("OHLCV frame is missing columns", {"symbol": symbol, "missing": missing})
    if "volume" not in out.columns:
        out["volume"] = 0.0

    out = out[list(OHLCV_COLUMNS)].apply(pd.to_numeric, errors="coerce").astype("float64")

    # Index → tz-aware UTC, sorted, unique
    idx = pd.to_datetime(out.index)
    idx = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
    out.index = idx
    out.index.name = "timestamp"
    out = out[~out.index.duplicated(keep="last")].sort_index()

    # Drop unusable rows
    prices = out[["open", "high", "low", "close"]]
    bad = prices.isna().any(axis=1) | (prices <= 0).any(axis=1)
    if bad.any():
        logger.debug(f"{symbol}: dropping {int(bad.sum())} rows with NaN/non-positive prices")
        out = out[~bad]

    # Repair inconsistent high/low (common with vendor rounding)
    out["high"] = out[["open", "high", "low", "close"]].max(axis=1)
    out["low"] = out[["open", "high", "low", "close"]].min(axis=1)
    out["volume"] = out["volume"].fillna(0.0).clip(lower=0.0)

    return out


def empty_ohlcv() -> pd.DataFrame:
    """An empty frame with the right columns and a UTC DatetimeIndex."""
    return pd.DataFrame(
        {c: pd.Series(dtype="float64") for c in OHLCV_COLUMNS},
        index=pd.DatetimeIndex([], tz="UTC", name="timestamp"),
    )


def detect_outliers(df: pd.DataFrame, z: float = 8.0) -> pd.Series:
    """
    Flag bars whose log return is more than ``z`` robust standard deviations
    (MAD-based) from the median. Useful for spotting bad ticks before training.
    """
    if len(df) < 3:
        return pd.Series(False, index=df.index)
    r = np.log(df["close"]).diff()
    med = r.median()
    mad = (r - med).abs().median() * 1.4826
    if not np.isfinite(mad) or mad == 0:
        return pd.Series(False, index=df.index)
    return ((r - med).abs() / mad > z).fillna(False)
