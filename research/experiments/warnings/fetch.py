"""Download the daily histories for the warning-sign study into a folder outside the repo.

    python research/experiments/warnings/fetch.py OUT_DIR

Prices come from Yahoo and must never be committed. Only 2000 to 2008 and 2018 to 2022
are kept, so the reserved years cannot leak into a result. The one exception is futures
positions, which keep 2015 to 2017 because their sign looks back three years.
"""

from __future__ import annotations

import csv
import io
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd

SYMBOLS = ("SPY", "LQD", "HYG", "IEF", "^VIX", "^VIX3M", "^MOVE", "^SKEW", "^VVIX",
           "HG=F", "GC=F", "AUDJPY=X", "XLU", "XLF", "GBPUSD=X", "^IRX")


CBOE = "https://cdn.cboe.com"
CFTC = "https://www.cftc.gov/files/dea/history"
FRED = "https://fred.stlouisfed.org/graph/fredgraph.csv"


def download(url: str, tries: int = 5) -> bytes:
    # Yahoo refuses clients that do not look like a browser; FRED drops ones that pretend to.
    agent = "python-urllib" if url.startswith(FRED) else "Mozilla/5.0"
    request = urllib.request.Request(url, headers={"User-Agent": agent})
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(request, timeout=180) as reply:
                return bytes(reply.read())
        except urllib.error.HTTPError as error:
            if error.code in (403, 404):
                raise
            last: Exception = error
        except (OSError, EOFError) as error:
            last = error
        time.sleep(2**attempt)
    raise RuntimeError(f"gave up on {url}") from last


def keep(series: pd.Series, first_late_year: int = 2018) -> pd.Series:
    series = series.sort_index()
    year = series.index.year
    return series[(year >= 2000) & ((year <= 2008) | ((year >= first_late_year) & (year <= 2022)))]


def baa_spread() -> pd.Series:
    """Moody's Baa yield less the 10-year Treasury yield, by the day it describes."""
    parts = []
    for name in ("DBAA", "DGS10"):
        text = download(f"{FRED}?id={name}&cosd=2000-01-01&coed=2022-12-31").decode("utf-8")
        frame = pd.read_csv(io.StringIO(text), index_col=0, parse_dates=True, na_values=".")
        parts.append(frame[name])
    return keep((parts[0] - parts[1]).dropna())


def futures_position() -> pd.Series:
    """Large speculators' net S&P 500 futures as a share of open interest, by its Tuesday.

    One full-size contract counts as five E-minis.
    """
    size = {"138741": 5.0, "13874A": 1.0}
    net: dict[str, float] = {}
    interest: dict[str, float] = {}
    for name in ("1986_2016", *map(str, range(2017, 2023))):
        archive = zipfile.ZipFile(io.BytesIO(download(f"{CFTC}/deacot{name}.zip")))
        text = archive.read(archive.namelist()[0]).decode("latin-1")
        # Match on the code: the E-mini's name changed in February 2022.
        lines = (line for line in text.splitlines() if ",138741," in line or ",13874A," in line)
        for row in csv.reader(lines):
            weight = size.get(row[3].strip())
            if weight is None:
                continue
            day = row[2].strip()
            net[day] = net.get(day, 0) + weight * (float(row[8]) - float(row[9]))
            interest[day] = interest.get(day, 0) + weight * float(row[7])
    share = pd.Series({pd.Timestamp(day): net[day] / interest[day] for day in net})
    return keep(share, first_late_year=2015)


def put_call(trading_days: pd.DatetimeIndex) -> pd.Series:
    """Cboe equity put/call ratio: one file to 4 October 2019, then one page a day."""
    text = download(f"{CBOE}/resources/options/volume_and_call_put_ratios/equitypc.csv")
    found: dict[pd.Timestamp, float] = {}
    for row in csv.reader(text.decode("latin-1").splitlines()):
        if len(row) >= 5 and row[0][:1].isdigit():
            found[pd.to_datetime(row[0], format="%m/%d/%Y")] = float(row[4])

    def page(day: pd.Timestamp) -> tuple[pd.Timestamp, float | None]:
        url = f"{CBOE}/data/us/options/market_statistics/daily/{day.date()}_daily_options"
        try:
            ratios = json.loads(download(url))["ratios"]
        except urllib.error.HTTPError:
            return day, None
        value = next((r["value"] for r in ratios if r["name"] == "EQUITY PUT/CALL RATIO"), None)
        return day, None if value is None else float(value)

    later = [day for day in trading_days if day > max(found)]
    with ThreadPoolExecutor(4) as pool:
        pages = list(pool.map(page, later))
    print("put/call days with no page:", [str(d.date()) for d, v in pages if v is None])
    found.update({day: value for day, value in pages if value is not None})
    return keep(pd.Series(found))


def fetch(symbol: str) -> pd.DataFrame:
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}"
           "?period1=946684800&period2=1672531200&interval=1d&events=div%2Csplit")
    result = json.loads(download(url))["chart"]["result"][0]
    quote = result["indicators"]["quote"][0]
    stamps = pd.to_datetime(result["timestamp"], unit="s", utc=True)
    days = stamps.tz_convert(result["meta"]["exchangeTimezoneName"]).tz_localize(None).normalize()
    frame = pd.DataFrame({"open": quote["open"], "close": quote["close"]}, index=days)
    adjusted = result["indicators"].get("adjclose")
    frame["adj"] = adjusted[0]["adjclose"] if adjusted else frame["close"]
    frame = frame.dropna(subset=["close"])
    frame = frame[~frame.index.duplicated(keep="last")].sort_index()
    return frame[(frame.index.year <= 2008) | (frame.index.year.isin(range(2018, 2023)))]


def main() -> None:
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    for symbol in SYMBOLS:
        frame = fetch(symbol)
        name = symbol.strip("^").replace("=", "_")
        frame.to_csv(out / f"{name}.csv", encoding="utf-8")
        counts = frame.groupby(frame.index.year).size().to_dict()
        print(f"{symbol:9} {frame.index[0].date()} {counts}")
    spy = pd.read_csv(out / "SPY.csv", index_col=0, parse_dates=True, encoding="utf-8")
    others = {"BAA": baa_spread(), "COT": futures_position(), "PUTCALL": put_call(spy.index)}
    for name, series in others.items():
        series.rename("adj").to_csv(out / f"{name}.csv", encoding="utf-8")
        print(f"{name:9} {series.groupby(series.index.year).size().to_dict()}")


if __name__ == "__main__":
    main()
