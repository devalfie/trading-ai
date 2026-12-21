"""Real daily prices from pinned PyPI wheels (URL + SHA-256), cached locally.

* ``tech``:  AAPL, MSFT, IBM, GOOG (2004+), FB (2012+) to 2013-03 — bokeh_sampledata
* ``later``: SPX (S&P 500 index) and COMP (Nasdaq Composite) 1999-2018 — arch;
             MSFT 1986-2017 — pmdarima

Prices are back-adjusted with ``Adj Close`` where the source has it. The
indices are price indices (no dividends).
"""

from __future__ import annotations

import gzip
import hashlib
import io
import os
import tarfile
import urllib.request
import zipfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import pandas as pd


def cache_dir() -> Path:
    return Path(os.environ.get("TRADING_BENCH_CACHE",
                               Path.home() / ".cache" / "trading-ai" / "bench"))


@dataclass(frozen=True)
class Wheel:
    url: str
    sha256: str


WHEELS = {
    "bokeh": Wheel("https://files.pythonhosted.org/packages/d2/85/a2aa02de6c3027005c13da87fc71af"
                   "5103e861871121c86266456a332c37/bokeh_sampledata-2026.3-py3-none-any.whl",
                   "b50d0f4937735d3a8cfe622c268440a56119ef76800c053ecdf2aab04dd54914"),
    "arch": Wheel("https://files.pythonhosted.org/packages/8f/b5/bb4e8a02ea23f6ee5561685c82e2cd"
                  "3c4860dc2bb77de0585e6e33416ec0/arch-9.0.0-cp313-cp313-manylinux2014_x86_64."
                  "manylinux_2_17_x86_64.manylinux_2_28_x86_64.whl",
                  "6695047576ba188ed1fe3b0fc130c7a40f6430d70119cdd7570c4d8745fc3c8f"),
    "pmdarima": Wheel("https://files.pythonhosted.org/packages/c7/e0/22c7259125343e5ccbd574092"
                      "116a3ccadbf58a84023ef32f4222a321d5b/pmdarima-2.1.1-cp313-cp313-manylinux"
                      "2014_x86_64.manylinux_2_17_x86_64.manylinux_2_28_x86_64.whl",
                      "b4df5236a8be6e4995cc922573a8cee93f306c1576681b290bbfda3d4c9f6c50"),
}


def _wheel(name: str) -> zipfile.ZipFile:
    w = WHEELS[name]
    path = cache_dir() / w.url.rsplit("/", 1)[1]
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(w.url, timeout=120) as resp:  # noqa: S310 (pinned https)
            blob = resp.read()
        if hashlib.sha256(blob).hexdigest() != w.sha256:
            raise RuntimeError(f"checksum mismatch for {path.name}")
        tmp = path.with_suffix(".part")
        tmp.write_bytes(blob)
        tmp.replace(path)
    blob = path.read_bytes()
    if hashlib.sha256(blob).hexdigest() != w.sha256:
        raise RuntimeError(f"checksum mismatch for cached {path} (delete it and re-run)")
    return zipfile.ZipFile(io.BytesIO(blob))


def bars(df: pd.DataFrame, date_col: str, date_format: str | None = None) -> pd.DataFrame:
    """Normalise a raw OHLCV frame: lower-case columns, UTC index, adjusted prices."""
    df = df.copy()
    df.columns = [c.strip().lower().replace(" ", "_") for c in df.columns]
    df.index = pd.DatetimeIndex(pd.to_datetime(df[date_col], format=date_format, utc=True),
                                name="timestamp")
    df = df.sort_index()
    if "adj_close" in df.columns:
        factor = df["adj_close"] / df["close"]
        for col in ("open", "high", "low", "close"):
            df[col] = df[col] * factor
        df["volume"] = df["volume"] / factor
    return df[["open", "high", "low", "close", "volume"]].astype(float)


@lru_cache(maxsize=1)
def load_prices() -> dict[str, dict[str, pd.DataFrame]]:
    """{source: {symbol: bars}}; 'MSFT' exists in both sources with different spans."""
    z = _wheel("bokeh")
    raw = pd.read_csv(io.BytesIO(gzip.decompress(z.read("bokeh_sampledata/_data/stocks.csv.gz"))))
    tech = {str(s): bars(g, "date") for s, g in raw.groupby("Ticker")}
    a = _wheel("arch")
    idx = {sym: bars(pd.read_csv(io.BytesIO(gzip.decompress(
               a.read(f"arch/data/{name}/{name}.csv.gz")))), "date", "%m/%d/%Y")
           for sym, name in (("SPX", "sp500"), ("COMP", "nasdaq"))}
    p = _wheel("pmdarima")
    with tarfile.open(fileobj=io.BytesIO(p.read("pmdarima/datasets/data/msft.tar.gz"))) as tf:
        member = tf.extractfile("msft.csv")
        assert member is not None
        msft = bars(pd.read_csv(member), "date")
    return {"tech": tech, "later": {**idx, "MSFT": msft}}
