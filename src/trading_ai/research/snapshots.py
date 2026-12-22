"""Content-hashed OHLCV snapshots for reproducible research."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd

COLUMNS = ["open", "high", "low", "close", "volume"]


def frame_hash(df: pd.DataFrame) -> str:
    """SHA-256 of a canonical rendering of the bars (UTC timestamps, OHLCV, 10 sig. digits)."""
    idx = pd.DatetimeIndex(df.index)
    idx = idx.tz_localize(UTC) if idx.tz is None else idx.tz_convert(UTC)
    canon = pd.DataFrame({c: df[c].astype(float) for c in COLUMNS if c in df.columns})
    canon.index = idx.strftime("%Y-%m-%dT%H:%M:%SZ")
    body = canon.to_csv(float_format="%.10g", lineterminator="\n").encode()
    return hashlib.sha256(body).hexdigest()


@dataclass(frozen=True)
class SnapshotRef:
    symbol: str
    timeframe: str
    sha256: str
    rows: int
    first: str
    last: str
    source: str

    @property
    def short(self) -> str:
        return self.sha256[:12]


class BarSnapshotStore:
    """
    Stores bar frames under ``root/<symbol>/<timeframe>/<sha12>.parquet`` with a
    JSON manifest beside each. Saving the same bars twice is a no-op; loading
    verifies the hash, so a result can always be tied to its exact input.
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def _dir(self, symbol: str, timeframe: str) -> Path:
        safe = symbol.replace("/", "-")
        return self.root / safe / timeframe

    def save(self, symbol: str, timeframe: str, df: pd.DataFrame, source: str = "") -> SnapshotRef:
        if df.empty:
            raise ValueError(f"refusing to snapshot empty bars for {symbol}")
        digest = frame_hash(df)
        ref = SnapshotRef(symbol, timeframe, digest, len(df), str(df.index[0]), str(df.index[-1]),
                          source)
        d = self._dir(symbol, timeframe)
        path = d / f"{ref.short}.parquet"
        if not path.exists():
            d.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            df[[c for c in COLUMNS if c in df.columns]].to_parquet(tmp)
            tmp.replace(path)
            meta = {**ref.__dict__, "saved_at": datetime.now(UTC).isoformat()}
            (d / f"{ref.short}.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        return ref

    def load(self, symbol: str, timeframe: str, sha256: str) -> pd.DataFrame:
        path = self._dir(symbol, timeframe) / f"{sha256[:12]}.parquet"
        df = pd.read_parquet(path)
        actual = frame_hash(df)
        if actual != sha256 and not actual.startswith(sha256):
            raise ValueError(f"snapshot {path} is corrupt: hash {actual[:12]} != {sha256[:12]}")
        return df

    def snapshot(self, provider: Any, symbols: list[str], timeframe: Any,
                 start: datetime, end: datetime, source: str = "",
                 ) -> tuple[dict[str, pd.DataFrame], dict[str, SnapshotRef]]:
        """Fetch bars from ``provider``, store them, and return (tape, refs)."""
        tf = getattr(timeframe, "value", str(timeframe))
        tape: dict[str, pd.DataFrame] = {}
        refs: dict[str, SnapshotRef] = {}
        for sym in symbols:
            df = provider.get_bars(sym, timeframe, start=start, end=end)
            if df is None or df.empty:
                continue
            refs[sym] = self.save(sym, tf, df, source=source)
            tape[sym] = df
        return tape, refs
