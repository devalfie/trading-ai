"""
trading_ai.data
===============
Market-data layer: providers, caching, cleaning and resampling.

    from trading_ai.data import YFinanceProvider
    df = YFinanceProvider().get_bars("AAPL", TimeFrame.D1, start=datetime(2022, 1, 1))
"""

from trading_ai.data.providers import (
    AlpacaDataProvider,
    CSVProvider,
    DataProvider,
    SyntheticProvider,
    YFinanceProvider,
    default_provider,
    get_provider,
)
from trading_ai.data.resample import resample_ohlcv
from trading_ai.data.validation import OHLCV_COLUMNS, detect_outliers, normalize_ohlcv

__all__ = [
    "DataProvider",
    "AlpacaDataProvider",
    "YFinanceProvider",
    "SyntheticProvider",
    "CSVProvider",
    "get_provider",
    "default_provider",
    "normalize_ohlcv",
    "resample_ohlcv",
    "detect_outliers",
    "OHLCV_COLUMNS",
]
