"""
trading_ai.data.providers.csv_provider
======================================
Read bars from local CSV/parquet files: ``<root>/<SYMBOL>_<tf>.csv``
(or ``.parquet``), e.g. ``data/bars/AAPL_1d.csv``. Handy for offline
research and for data you bought from another vendor.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pandas as pd

from trading_ai.core.exceptions import DataError
from trading_ai.core.models import TimeFrame
from trading_ai.data.providers.base import DataProvider


class CSVProvider(DataProvider):
    name = "csv"

    def __init__(self, root: str | Path = "data/bars", cache_ttl_seconds: float = 300.0) -> None:
        super().__init__(cache_ttl_seconds=cache_ttl_seconds)
        self.root = Path(root)

    def _fetch(
        self, symbol: str, timeframe: TimeFrame, start: datetime, end: datetime
    ) -> pd.DataFrame:
        stem = f"{symbol.replace('/', '-')}_{timeframe.value}"
        for ext in (".parquet", ".csv"):
            path = self.root / f"{stem}{ext}"
            if path.exists():
                if ext == ".parquet":
                    return pd.read_parquet(path)
                df = pd.read_csv(path)
                ts_col = next(
                    (c for c in df.columns if c.lower() in ("timestamp", "date", "datetime", "time")),
                    df.columns[0],
                )
                return df.set_index(pd.to_datetime(df.pop(ts_col), utc=True))
        raise DataError("No local data file", {"symbol": symbol, "looked_for": str(self.root / stem)})
