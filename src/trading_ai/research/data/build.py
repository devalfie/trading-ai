"""Rebuild the price corpus from its pinned sources.

    python -m trading_ai.research.data.build --out DIR [--src DIR] [--fetch] [--write-manifest]

``--fetch`` checks out only the needed paths of each source at its pinned
commit. Downloaded files are treated as data: parsed as CSV/Parquet, never run.
Without ``--write-manifest`` the build must reproduce the committed checksums.
The cross-check source is a Parquet file, so building needs ``pyarrow``.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import subprocess
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click
import numpy as np
import pandas as pd

from trading_ai.research.data.loader import MANIFEST
from trading_ai.research.data.sources import SOURCES, Source

OHLC = ["open", "high", "low", "close"]
ETFS = (
    "SPY", "QQQ", "IWM", "DIA", "MDY", "EFA", "EEM", "VNQ",                 # stocks, property
    "TLT", "IEF", "SHY", "LQD", "HYG", "AGG", "TIP",                        # bonds
    "GLD", "SLV", "DBC", "USO",                                             # commodities
    "XLK", "XLF", "XLE", "XLV", "XLI", "XLP", "XLY", "XLU", "XLB",          # US sectors
)
VAULT_START = "2023-01-01"
MIN_ROWS = 60
JUMP = 0.60                # a bigger one-day move needs a second source or heavy volume
REUSE_DAYS = 10            # rows this long after a takeover belong to another company
# Checked by hand: PG&E rose 75% when investigators cleared it of the Tubbs fire.
REAL_JUMPS = {("PCG", "2019-01-24")}
# Bankrupt or seized companies that carried on under an over-the-counter ticker.
# Their huge daily moves are real.
CONTINUES_AS = {"LEH": "LEHMQ", "FNM": "FNMA", "FRE": "FMCC", "ABK": "ABKFQ"}


@dataclass(frozen=True)
class Group:
    name: str
    source: str
    start: str
    end: str
    stocks: bool
    vault: bool = False


# The vault is its own group so that nothing in it, not even whether a series
# passes the checks, can influence the development data.
GROUPS = (
    Group("etf_2005", "stooq2017", "2005-02-25", "2017-11-10", False),
    Group("etf_2019", "brownbear", "2019-01-02", "2022-12-31", False),
    Group("stocks_2005", "qstk", "2005-01-03", "2012-09-12", True),
    Group("stocks_2012", "stooq2017", "2012-01-03", "2017-11-10", True),
    Group("stocks_2019", "brownbear", "2019-01-02", "2022-12-31", True),
    Group("vault_etf_2023", "brownbear", VAULT_START, "2026-08-28", False, vault=True),
    Group("vault_stocks_2023", "brownbear", VAULT_START, "2026-08-28", True, vault=True),
)


# ── sources ──────────────────────────────────────────────────

def _git(where: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(where), *args], check=True, capture_output=True,
                          text=True, encoding="utf-8").stdout.strip()


def fetch(src: Path, s: Source) -> None:
    where = src / s.key
    if not (where / ".git").exists():
        where.mkdir(parents=True, exist_ok=True)
        _git(where, "init", "-q")
        _git(where, "remote", "add", "origin", f"https://github.com/{s.repo}")
    _git(where, "fetch", "-q", "--depth", "1", "origin", s.commit)
    _git(where, "checkout", "-q", s.commit, "--", *s.paths)


def verify(src: Path, s: Source) -> None:
    """The files on disk are exactly those in the pinned commit."""
    where = src / s.key
    if _git(where, "ls-files", "--others", "--", *s.paths):
        raise click.ClickException(f"{s.key}: extra files that are not in the source")
    if _git(where, "diff", "--name-only", s.commit, "--", *s.paths):
        raise click.ClickException(f"{s.key}: files differ from commit {s.commit[:12]}")


def price_path(src: Path, source: str, sym: str, etf: bool = False) -> Path:
    file = sym.replace(".", "-")
    if source == "stooq2017":
        return src / source / ("ETFs" if etf else "Stocks") / f"{file.lower()}.us.txt"
    sub = {"qstk": "QSTK/QSData/Yahoo", "brownbear": "symbol-cache"}[source]
    return src / source / sub / f"{file}.csv"


# ── cleaning ─────────────────────────────────────────────────

def clean(raw: pd.DataFrame) -> pd.DataFrame:
    """Adjusted OHLCV on a date index: bad rows dropped, dead head and tail trimmed."""
    df = raw.rename(columns=lambda c: str(c).strip().lower().replace(" ", "_"))
    df.index = pd.to_datetime(df.pop("date"), format="%Y-%m-%d", errors="coerce")
    df = df.apply(pd.to_numeric, errors="coerce").replace([np.inf, -np.inf], np.nan)
    if "adj_close" in df:
        factor = df["adj_close"] / df["close"]
        df[OHLC] = df[OHLC].mul(factor, axis=0)
        df["volume"] = df["volume"] / factor
    df = df[[*OHLC, "volume"]]
    df = df[df.index.notna()].dropna()
    df = df[(df[OHLC] > 0).all(axis=1) & (df["volume"] >= 0)].sort_index()
    df = df[~df.index.duplicated(keep="last")]
    df["high"] = df[OHLC].max(axis=1)
    df["low"] = df[OHLC].min(axis=1)
    live = np.flatnonzero((df["volume"] > 0) & (df["close"].diff().fillna(1.0) != 0))
    return df.iloc[live[0]:live[-1] + 1] if len(live) else df.iloc[:0]


def read_prices(path: Path) -> pd.DataFrame | None:
    if not path.is_file() or path.stat().st_size == 0:
        return None
    df = clean(pd.read_csv(path))
    return df if len(df) else None


def disagreement(a: pd.Series, b: pd.Series, limit: float) -> tuple[float, int]:
    """Share of shared days whose daily returns differ by more than ``limit``."""
    both = pd.concat([a, b], axis=1, join="inner").dropna().pct_change().dropna()
    if not len(both):
        return 1.0, 0
    return float(((both.iloc[:, 0] - both.iloc[:, 1]).abs() > limit).mean()), len(both)


def suspicious_jumps(df: pd.DataFrame) -> list[str]:
    """Huge one-day moves without the heavy volume a real one brings."""
    move = df["close"].pct_change().abs()
    busy = df["volume"] >= 3 * df["volume"].rolling(60, min_periods=5).median()
    return [str(d.date()) for d in df.index[(move > JUMP) & ~busy]]


# ── who a ticker was ─────────────────────────────────────────

def resolve(ticker: str, day: str, vintage: str, changes: pd.DataFrame) -> tuple[str, str, str]:
    """Follow renames from ``day`` to the date a price file was saved.

    Returns (ticker in that file, day it left the index or "", why it left).
    """
    seen = {ticker}
    while True:
        gone = changes[(changes["action"] == "remove") & (changes["ticker"] == ticker)
                       & (changes["date"] > day) & (changes["date"] <= vintage)]
        if gone.empty:
            return ticker, "", ""
        row = gone.iloc[0]
        if row["reason"] != "rename" or not row["related"] or row["related"] in seen:
            return ticker, row["date"], row["reason"]
        ticker, day = row["related"], row["date"]
        seen.add(ticker)


def reused(ticker: str, left: str, vintage: str, changes: pd.DataFrame) -> bool:
    """A different company joined the index under this ticker before the file was saved."""
    old = changes[(changes["action"] == "remove") & (changes["ticker"] == ticker)
                  & (changes["date"] == left)]
    back = changes[(changes["action"] == "add") & (changes["ticker"] == ticker)
                   & (changes["date"] > left) & (changes["date"] <= vintage)]
    names = {str(c).split()[0].strip(",.").lower() for c in old["company"] if c}
    return any(why == "rename" or str(c).split()[0].strip(",.").lower() not in names
               for c, why in zip(back["company"], back["reason"], strict=True) if c)


# ── assembling ───────────────────────────────────────────────

def _check(sym: str, df: pd.DataFrame, refs: dict[str, pd.Series], etf: bool) -> dict[str, Any]:
    limit, allowed = (0.005, 0.025) if etf else (0.01, 0.02)
    best: dict[str, Any] = {}
    for name, ref in refs.items():
        share, days = disagreement(df["close"], ref, limit)
        if days >= 100 and (not best or share < best["off"]):
            best = {"ref": name, "off": round(share, 4), "days": days}
    jumps = [] if sym in CONTINUES_AS.values() else [
        d for d in suspicious_jumps(df) if (sym, d) not in REAL_JUMPS]
    if best and best["off"] <= allowed:
        status = "confirmed"
    elif best:
        status = "rejected: sources disagree"
    elif jumps:
        status = f"rejected: unexplained jump {jumps[0]}"
    else:
        status = "single source"
    return {"status": status, "rows": len(df), "first": str(df.index[0].date()),
            "last": str(df.index[-1].date()), **best}


def _one(args: tuple[Path, Group, str, str, Path]) -> tuple[str, pd.DataFrame | None,
                                                            dict[str, Any]]:
    src, g, sym, stop, cache = args
    df = read_prices(price_path(src, g.source, sym, etf=not g.stocks))
    if df is not None:
        df = df.loc[g.start:g.end]
    if df is None or len(df) < MIN_ROWS:
        return sym, None, {"status": "no prices"}
    if stop:
        if df.index[-1] > pd.Timestamp(stop) + pd.Timedelta(days=REUSE_DAYS):
            return sym, None, {"status": f"rejected: ticker reused after {stop}"}
        df = df.loc[:stop]
        if len(df) < MIN_ROWS:
            return sym, None, {"status": "no prices"}
    refs: dict[str, pd.Series] = {}
    closes = pd.read_pickle(cache)       # written by this build a moment ago
    if sym in closes:
        refs["herding"] = closes[sym].dropna()
    if g.source == "qstk":
        other = read_prices(price_path(src, "stooq2017", sym))
        if other is not None:
            refs["stooq2017"] = other["close"]
    if g.name == "stocks_2012":
        other = read_prices(price_path(src, "qstk", sym))
        if other is not None:
            refs["qstk"] = other["close"]
    return sym, df, _check(sym, df, refs, etf=not g.stocks)


def membership(src: Path, g: Group, changes: pd.DataFrame, intervals: pd.DataFrame,
               vintage: str) -> tuple[list[dict[str, str]], dict[str, str]]:
    """One row per index stint overlapping the group, plus where each file must stop."""
    rows: list[dict[str, str]] = []
    wants: dict[str, set[str]] = {}
    for iv in intervals.itertuples(index=False):
        if iv.start_date > g.end or (iv.end_date and iv.end_date <= g.start):
            continue
        sym, left, why = resolve(iv.ticker, iv.start_date, vintage, changes)
        stop = ""
        if left:
            alias = CONTINUES_AS.get(sym, "")
            if alias and price_path(src, g.source, alias).exists():
                sym = alias
            elif reused(sym, left, vintage, changes):
                sym = ""
            elif why in ("acquired", "bankruptcy"):
                stop = left
        rows.append({"group": g.name, "member": iv.ticker, "company": iv.company,
                     "start": iv.start_date, "end": iv.end_date, "symbol": sym})
        if sym:
            wants.setdefault(sym, set()).add(stop)
            rows[-1]["stop"] = stop
    # When one company under a ticker was bought and another still uses it, the
    # saved file belongs to the one still using it.
    stops = {sym: "" if "" in w else max(w) for sym, w in wants.items()}
    for row in rows:
        if row["symbol"] and row.pop("stop") != stops[row["symbol"]]:
            row["symbol"] = ""
    return rows, stops


def encode(frames: dict[str, pd.DataFrame]) -> bytes:
    """Deterministic gzip CSV."""
    parts = []
    for sym in sorted(frames):
        f = frames[sym].copy()
        f.insert(0, "symbol", sym)
        f.insert(1, "date", f.index.strftime("%Y-%m-%d"))
        parts.append(f)
    text = pd.concat(parts).to_csv(index=False, float_format="%.6g", lineterminator="\n")
    return gzip.compress(text.encode(), mtime=0)


def build(src: Path, jobs: int, work: Path) -> tuple[dict[str, bytes], dict[str, Any]]:
    base = src / "sp500"
    text = {"dtype": str, "keep_default_na": False}
    changes = pd.read_csv(base / "inputs/sp500_changes.csv", **text)  # type: ignore[call-overload]
    intervals = pd.read_csv(base / "S&P 500 Ticker Intervals.csv",
                            **text)  # type: ignore[call-overload]
    closes = pd.read_parquet(src / "herding" / SOURCES["herding"].paths[0])
    closes.index = pd.to_datetime(closes.index)
    cache = work / "closes.pkl"
    closes.to_pickle(cache)

    files: dict[str, bytes] = {}
    groups: dict[str, Any] = {}
    members: list[dict[str, str]] = []
    checks: dict[str, Any] = {}
    for g in GROUPS:
        stops = dict.fromkeys(ETFS, "")
        rows: list[dict[str, str]] = []
        if g.stocks:
            rows, stops = membership(src, g, changes, intervals, SOURCES[g.source].vintage)
        with ProcessPoolExecutor(max_workers=jobs) as pool:
            done = list(pool.map(_one, [(src, g, s, stops[s], cache) for s in sorted(stops)],
                                 chunksize=16))
        good = {s: f for s, f, c in done
                if f is not None and not c["status"].startswith("rejected")}
        checks[g.name] = {s: c for s, _, c in done}
        for r in rows:
            r["symbol"] = r["symbol"] if r["symbol"] in good else ""
        if not g.vault:
            members += rows
        files[f"{g.name}.csv.gz"] = encode(good)
        groups[g.name] = {"file": f"{g.name}.csv.gz", "vault": g.vault, "stocks": g.stocks,
                          "source": g.source, "symbols": len(good),
                          "start": str(min(f.index[0] for f in good.values()).date()),
                          "end": str(max(f.index[-1] for f in good.values()).date())}
    buf = io.StringIO()
    pd.DataFrame(members).to_csv(buf, index=False, lineterminator="\n")
    files["membership.csv"] = buf.getvalue().encode()
    return files, {"groups": groups, "checks": checks}


@click.command()
@click.option("--src", type=click.Path(path_type=Path), default=Path("corpus-src"),
              show_default=True, help="Where source checkouts live")
@click.option("--out", type=click.Path(path_type=Path), required=True)
@click.option("--fetch/--no-fetch", "do_fetch", default=False)
@click.option("--jobs", default=4, show_default=True)
@click.option("--write-manifest", is_flag=True, help="Accept the result as the new pinned corpus")
def main(src: Path, out: Path, do_fetch: bool, jobs: int, write_manifest: bool) -> None:
    for s in SOURCES.values():
        if do_fetch:
            fetch(src, s)
        verify(src, s)
    out.mkdir(parents=True, exist_ok=True)
    files, info = build(src, jobs, src)
    pins = {n: {"sha256": hashlib.sha256(b).hexdigest(), "bytes": len(b)}
            for n, b in sorted(files.items())}
    # Groups fetched from an API (alpaca.py) are not rebuilt here; keep their pins.
    old = json.loads(MANIFEST.read_text(encoding="utf-8"))
    api = {n: g for n, g in old.get("groups", {}).items() if g.get("source") == "alpaca"}
    api_files = {f for g in api.values() for f in (g["file"], g.get("membership")) if f}
    if not write_manifest:
        want = {n: p for n, p in old["files"].items() if n not in api_files}
        if pins != want:
            raise click.ClickException("the rebuild does not match manifest.json; nothing written")
    for name, blob in files.items():
        (out / name).write_bytes(blob)
    (out / "checks.json").write_text(json.dumps(info["checks"], indent=1, sort_keys=True), encoding="utf-8")
    if write_manifest:
        doc = {"vault_start": VAULT_START, "files": pins, "groups": info["groups"],
               "sources": {s.key: {"repo": s.repo, "commit": s.commit, "licence": s.licence}
                           for s in SOURCES.values()}}
        if api:
            doc["groups"] |= api
            doc["files"] |= {n: old["files"][n] for n in api_files}
            doc["sources"]["alpaca"] = old["sources"]["alpaca"]
        MANIFEST.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    for name, c in info["checks"].items():
        tally = pd.Series([v["status"].split(" 2")[0].split(" after")[0]
                           for v in c.values()]).value_counts().to_dict()
        click.echo(f"{name}: {tally}")


if __name__ == "__main__":
    main()
