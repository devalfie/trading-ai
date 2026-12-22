"""
Every US-listed stock and ETF, from the free Nasdaq Trader symbol directory.

The files are outside input. A symbol is accepted only if it matches a strict
pattern (it ends up in a file name and a URL), and security names are used for
classification and never passed anywhere else.

Each day's listing is saved, so from the first run on the record includes
companies that later disappear.
"""

from __future__ import annotations

import io
import re
from collections.abc import Callable
from datetime import date
from pathlib import Path

import pandas as pd
import requests
from loguru import logger

from trading_ai.universe.files import replace_atomically

BASE = "https://www.nasdaqtrader.com/dynamic/SymDir/"
FILES = ("nasdaqlisted.txt", "otherlisted.txt")
MIN_ROWS = {"nasdaqlisted.txt": 1500, "otherlisted.txt": 2000}   # fewer means a broken download
MAX_LISTING_AGE_DAYS = 5     # a saved listing this old still serves if today's download fails

_SYMBOL = re.compile(r"^[A-Z]{1,5}(\.[A-Z])?$")   # "$" (preferreds) and junk fail this

_NOT_COMMON = re.compile(
    r"\bwarrants?\b|\brights?$|\brights?\b(?=.*\bto (receive|acquire|purchase)\b)|- rights?\b|"
    r"\bunits?$|- units?\b|\bunits?, each\b|\bpreferred\b|\bpreference\b|"
    r"depositary shares?,? (each )?representing .*(interest|preferred)|"
    r"\bnotes? due\b|\bsenior notes\b|\bdebentures?\b|\bETNs?\b|exchange[- ]traded notes?|"
    r"%", re.IGNORECASE)

# A fund is not a warrant, unit or preferred share, whatever it holds or is named after
# ("Preferred Securities ETF", "10% Buffer ETF"). Debt notes are still left out.
_DEBT = re.compile(r"\bETNs?\b|exchange[- ]traded notes?|\bnotes? due\b|\bsenior notes\b|"
                   r"\bdebentures?\b", re.IGNORECASE)

# Partnership "common units" (large pipeline companies) are ordinary shares, not SPAC units.
_PARTNERSHIP = re.compile(r"common units|limited partner", re.IGNORECASE)

# Leveraged and inverse funds, judged by name (ETFs only). "Short-Term",
# "Ultra-Short Bond" and "Short Duration" are ordinary bond funds and stay.
_GEARED = re.compile(
    r"leveraged|inverse|\b-?\d(\.\d+)?x\b|ultrapro|"
    r"ultrashort\b(?![- ](term|duration|income|bond|fixed|treasury))|"
    r"\bultra\b(?![- ]short)|\bbull\b|\bbear\b|daily target|"
    r"\bshort\b(?![- ](term|duration|maturity|treasury|bond|government|municipal|corporate|"
    r"income|muni))(?<!ultra short)(?<!ultra-short)(?<!enhanced short)|"
    r"\b(2|3)x\b", re.IGNORECASE)

_LONG_SHORT = re.compile(r"long[/ -]short", re.IGNORECASE)    # a hedged fund, not an inverse one


class ListingError(RuntimeError):
    """The directory could not be read and there is no recent saved copy."""


def exclusion(symbol: str, name: str, etf: bool) -> str | None:
    """Why this security is not scanned, or None to scan it."""
    if not _SYMBOL.match(symbol):
        return "symbol"
    if (_DEBT if etf else _NOT_COMMON).search(_PARTNERSHIP.sub("", name)):
        return "not common stock or fund"
    if etf and _GEARED.search(_LONG_SHORT.sub("", name)):
        return "leveraged or inverse"
    return None


def yahoo_symbol(symbol: str) -> str:
    return symbol.replace(".", "-")     # BRK.B is BRK-B at Yahoo


def parse(text: str, filename: str) -> pd.DataFrame:
    """One directory file → symbol, name, etf, exclusion."""
    lines = text.strip().splitlines()
    if not lines or not lines[-1].startswith("File Creation Time"):
        raise ListingError(f"{filename}: no footer, so the download is incomplete")
    raw = pd.read_csv(io.StringIO("\n".join(lines[:-1])), sep="|", dtype=str,
                      keep_default_na=False, quoting=3)
    symbol_col = "Symbol" if filename == "nasdaqlisted.txt" else "ACT Symbol"
    missing = {symbol_col, "Security Name", "ETF", "Test Issue"} - set(raw.columns)
    if missing:
        raise ListingError(f"{filename}: columns missing: {sorted(missing)}")
    if len(raw) < MIN_ROWS[filename]:
        raise ListingError(f"{filename}: only {len(raw)} rows")
    raw = raw[raw["Test Issue"] == "N"]
    if "Financial Status" in raw.columns:      # Q bankrupt, D deficient, E delinquent, ...
        raw = raw[raw["Financial Status"].isin(["N", ""])]
    out = pd.DataFrame({
        "symbol": raw[symbol_col].str.strip(),
        "name": raw["Security Name"].str.strip(),
        "etf": raw["ETF"] == "Y",
    })
    out["excluded"] = [exclusion(s, n, e) or "" for s, n, e in
                       zip(out["symbol"], out["name"], out["etf"])]
    return out


def http_get(url: str) -> str:
    resp = requests.get(url, timeout=30, headers={"User-Agent": "market-scan/1.0"})
    resp.raise_for_status()
    resp.encoding = "utf-8"
    return resp.text


def download(get: Callable[[str], str] = http_get) -> pd.DataFrame:
    frames = [parse(get(BASE + f), f) for f in FILES]
    return pd.concat(frames).drop_duplicates("symbol").sort_values("symbol", ignore_index=True)


def todays_listing(root: Path, today: date, get: Callable[[str], str] = http_get,
                   fallback: Callable[[], pd.DataFrame] | None = None
                   ) -> tuple[pd.DataFrame, date]:
    """
    Today's listing (saved under ``root/listings``), or a recent saved one.
    ``fallback`` supplies the list when the directory cannot be read.
    """
    folder = root / "listings"
    path = folder / f"{today.isoformat()}.csv.gz"
    if not path.exists():
        table = None
        for source in (lambda: download(get), fallback):
            if source is None:
                continue
            try:
                table = source()
                break
            except (requests.RequestException, ListingError, RuntimeError, ValueError) as exc:
                logger.warning(f"Symbol list not read: {exc}")
        if table is not None:
            found = table
            replace_atomically(path, lambda tmp: found.to_csv(tmp, index=False,
                                                              compression="gzip"))
    saved = sorted(p for p in folder.glob("*.csv.gz") if p.name[:10] <= today.isoformat())
    if saved:
        day = date.fromisoformat(saved[-1].name[:10])
        if (today - day).days <= MAX_LISTING_AGE_DAYS:
            # keep_default_na=False: "NA" is a real ticker.
            table = pd.read_csv(saved[-1], dtype={"symbol": str, "name": str, "excluded": str},
                                keep_default_na=False)
            return table, day
    raise ListingError("no symbol listing from the last few days")
