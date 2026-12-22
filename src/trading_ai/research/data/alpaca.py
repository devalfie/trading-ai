"""Fetch the 2018 check set from Alpaca's market-data API (read only).

    python -m trading_ai.research.data.alpaca --sp500 DIR --reference FILE --out DIR

``--sp500`` is the pinned membership checkout and ``--reference`` the pinned
Parquet of closes used to cross-check it (both are sources of ``build.py``).
Keys come from ``ALPACA_API_KEY`` and ``ALPACA_SECRET_KEY``. Only GET requests
to the price endpoint are made.

Alpaca re-adjusts its history after every new split or dividend, so a later
fetch does not reproduce the same bytes. The pinned files are the record.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import click
import pandas as pd

from trading_ai.research.data import build
from trading_ai.research.data.loader import MANIFEST

URL = "https://data.alpaca.markets/v2/stocks/bars"
# Bars before SCORING_START only warm the engine up (universe() needs 260 of them).
START, SCORING_START, END = "2016-12-01", "2018-01-01", "2018-12-31"
FIRST_SESSION = "2018-01-02"
BATCH = 100
PAUSE_S = 0.6              # well under the free plan's 200 requests a minute

Get = Callable[[dict[str, str]], dict[str, Any]]


def http_get(params: dict[str, str]) -> dict[str, Any]:
    key, secret = os.environ.get("ALPACA_API_KEY"), os.environ.get("ALPACA_SECRET_KEY")
    if not key or not secret:
        raise click.ClickException("set ALPACA_API_KEY and ALPACA_SECRET_KEY")
    req = urllib.request.Request(f"{URL}?{urllib.parse.urlencode(params)}",
                                 headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret})
    for attempt in range(4):
        time.sleep(PAUSE_S)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310 (fixed https)
                doc: dict[str, Any] = json.load(resp)
                return doc
        except urllib.error.HTTPError as exc:
            if exc.code != 429 or attempt == 3:
                raise click.ClickException(f"Alpaca answered HTTP {exc.code}") from None
            time.sleep(30)
    raise AssertionError("unreachable")


def fetch_bars(get: Get, asof: str, symbols: Iterable[str]) -> dict[str, pd.DataFrame]:
    """Adjusted daily bars. ``asof`` says on which day the tickers meant what they mean."""
    names = sorted(symbols)
    rows: dict[str, list[dict[str, Any]]] = {}
    for i in range(0, len(names), BATCH):
        params = {"symbols": ",".join(names[i:i + BATCH]), "timeframe": "1Day", "start": START,
                  "end": END, "asof": asof, "adjustment": "all", "feed": "sip", "limit": "10000"}
        while True:
            doc = get(params)
            for sym, bars in (doc.get("bars") or {}).items():
                rows.setdefault(sym, []).extend(bars)
            if not doc.get("next_page_token"):
                break
            params = {**params, "page_token": doc["next_page_token"]}
    out = {}
    for sym, bars in rows.items():
        df = pd.DataFrame({"date": [b["t"][:10] for b in bars],
                           **{name: [b[name[0]] for b in bars]
                              for name in ("open", "high", "low", "close", "volume")}})
        if df["date"].max() > END:
            raise click.ClickException(f"{sym}: a bar after {END} came back")
        df = build.clean(df)
        if len(df):
            out[sym] = df
    return out


def members(intervals: pd.DataFrame) -> list[dict[str, str]]:
    """Index stints that touch the scoring year."""
    hit = intervals[(intervals["start_date"] <= END)
                    & ((intervals["end_date"] == "") | (intervals["end_date"] > SCORING_START))]
    return [{"group": "stocks_2018", "member": r.ticker, "company": r.company,
             "start": r.start_date, "end": r.end_date, "symbol": r.ticker}
            for r in hit.itertuples(index=False)]


def collect(get: Get, rows: list[dict[str, str]]) -> dict[str, pd.DataFrame]:
    """Ask for each ticker as of the first day of the year it was in the index."""
    asof: dict[str, str] = {}
    for r in rows:
        day = max(r["start"], FIRST_SESSION)
        if r["member"] in asof:
            raise click.ClickException(f"{r['member']}: two companies used this ticker in 2018")
        asof[r["member"]] = day
    frames: dict[str, pd.DataFrame] = {}
    for day in sorted(set(asof.values())):
        frames |= fetch_bars(get, day, [s for s, d in asof.items() if d == day])
    return frames


def check(frames: dict[str, pd.DataFrame], reference: pd.DataFrame,
          etf: bool) -> tuple[dict[str, pd.DataFrame], dict[str, Any]]:
    good, report = {}, {}
    for sym, df in sorted(frames.items()):
        refs = {"herding": reference[sym].dropna()} if sym in reference else {}
        report[sym] = build._check(sym, df, refs, etf=etf)
        if not report[sym]["status"].startswith("rejected"):
            good[sym] = df
    return good, report


@click.command()
@click.option("--sp500", type=click.Path(path_type=Path, exists=True), required=True)
@click.option("--reference", type=click.Path(path_type=Path, exists=True), required=True)
@click.option("--out", type=click.Path(path_type=Path), required=True)
def main(sp500: Path, reference: Path, out: Path) -> None:
    """Fetch, check and pin the 2018 groups."""
    intervals = pd.read_csv(sp500 / "S&P 500 Ticker Intervals.csv", dtype=str,
                            keep_default_na=False)
    closes = pd.read_parquet(reference)
    closes.index = pd.to_datetime(closes.index)
    rows = members(intervals)
    etfs, etf_report = check(fetch_bars(http_get, FIRST_SESSION, build.ETFS), closes, etf=True)
    stocks, stock_report = check(collect(http_get, rows), closes, etf=False)
    for r in rows:
        r["symbol"] = r["symbol"] if r["symbol"] in stocks else ""
    buf = io.StringIO()
    pd.DataFrame(rows).to_csv(buf, index=False, lineterminator="\n")
    files = {"etf_2018.csv.gz": build.encode(etfs), "stocks_2018.csv.gz": build.encode(stocks),
             "membership_2018.csv": buf.getvalue().encode()}
    out.mkdir(parents=True, exist_ok=True)
    for name, blob in files.items():
        (out / name).write_bytes(blob)
    report = {"etf_2018": etf_report, "stocks_2018": stock_report}
    (out / "checks_2018.json").write_text(json.dumps(report, indent=1, sort_keys=True),
                                          encoding="utf-8")

    doc = json.loads(MANIFEST.read_text(encoding="utf-8"))
    doc["sources"]["alpaca"] = {"repo": "data.alpaca.markets (API, SIP feed)", "commit": "",
                                "licence": "Alpaca's market data terms; private use only"}
    for name, blob in files.items():
        doc["files"][name] = {"sha256": hashlib.sha256(blob).hexdigest(), "bytes": len(blob)}
    for name, frames, stock in (("etf_2018", etfs, False), ("stocks_2018", stocks, True)):
        doc["groups"][name] = {
            "file": f"{name}.csv.gz", "vault": False, "stocks": stock, "source": "alpaca",
            "symbols": len(frames), "scoring_start": SCORING_START,
            "start": str(min(f.index[0] for f in frames.values()).date()),
            "end": str(max(f.index[-1] for f in frames.values()).date())}
    doc["groups"]["stocks_2018"]["membership"] = "membership_2018.csv"
    MANIFEST.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    for name, rep in report.items():
        click.echo(f"{name}: " + str(pd.Series(
            [v["status"].split(" after")[0] for v in rep.values()]).value_counts().to_dict()))


if __name__ == "__main__":
    main()
