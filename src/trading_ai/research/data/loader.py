"""Load the pinned price corpus and pick stocks without hindsight.

    prices = load("etf_2005")                        # {symbol: OHLCV frame, UTC index}
    uni = universe("stocks_2005", "2007-11-23", 20)  # 20 most traded members that day
    prices = load("stocks_2005", uni.symbols)

Everything from 2023 on is the vault, a reserved final test. ``load`` never
returns it; ``load_vault`` does, after writing a line to the holdout log.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import random
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

import pandas as pd

SHARED = Path("/mnt/project-files/research/data")
MANIFEST = Path(__file__).with_name("manifest.json")
MIN_BARS = 260             # one year of history before a stock may be picked
LIQUIDITY_DAYS = 63
STALE_DAYS = 7             # a pick must have traded this recently


class CorpusError(RuntimeError):
    """The corpus on disk is not the pinned one, or the request makes no sense."""


class CorpusMissingError(CorpusError):
    """The corpus files are not on this machine."""


class VaultLockedError(CorpusError):
    """The reserved test set was requested through the ordinary door."""


@dataclass(frozen=True)
class Universe:
    asof: str
    members: int                    # index members that day
    symbols: tuple[str, ...]        # the picks (names in the price file)
    eligible: int                   # members with usable prices
    missing: tuple[str, ...]        # members without: the remaining survivorship gap

    @property
    def coverage(self) -> float:
        return self.eligible / self.members if self.members else 0.0


def corpus_dir() -> Path:
    env = os.environ.get("TRADING_CORPUS_DIR")
    return Path(env) if env else SHARED


@lru_cache(maxsize=4)
def _manifest(path: Path) -> dict[str, Any]:
    doc: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return doc


def manifest() -> dict[str, Any]:
    return _manifest(MANIFEST)


def _read(name: str) -> bytes:
    entry = manifest()["files"].get(name)
    if entry is None:
        raise CorpusError(f"{name} is not in the manifest; known: {sorted(manifest()['files'])}")
    path = corpus_dir() / name
    if not path.is_file():
        raise CorpusMissingError(f"{path} not found; set TRADING_CORPUS_DIR or run "
                            "`python -m trading_ai.research.data.build`")
    blob = path.read_bytes()
    if hashlib.sha256(blob).hexdigest() != entry["sha256"]:
        raise CorpusError(f"checksum mismatch for {path}: it is not the pinned file")
    return blob


@lru_cache(maxsize=8)
def _table(name: str, directory: Path) -> dict[str, pd.DataFrame]:
    raw = pd.read_csv(io.BytesIO(_read(name)), compression="gzip", dtype={"symbol": str},
                      keep_default_na=False,
                      na_values={c: [""] for c in ("open", "high", "low", "close", "volume")})
    raw["timestamp"] = pd.to_datetime(raw.pop("date"), format="%Y-%m-%d", utc=True)
    out = {}
    for sym, g in raw.groupby("symbol", sort=True):
        out[str(sym)] = g.drop(columns="symbol").set_index("timestamp").astype(float)
    return out


def _load(name: str, symbols: Iterable[str] | None) -> dict[str, pd.DataFrame]:
    table = _table(name, corpus_dir())
    wanted = list(table) if symbols is None else list(symbols)
    absent = [s for s in wanted if s not in table]
    if absent:
        raise CorpusError(f"no prices in {name} for {absent}")
    return {s: table[s].copy() for s in wanted}


def groups() -> list[str]:
    return sorted(k for k, v in manifest()["groups"].items() if not v["vault"])


def load(group: str, symbols: Iterable[str] | None = None) -> dict[str, pd.DataFrame]:
    """Adjusted daily bars for one group, checked against the pinned SHA-256."""
    info = manifest()["groups"].get(group)
    if info is None:
        raise CorpusError(f"no group {group!r}; pick from {groups()}")
    if info["vault"]:
        raise VaultLockedError(f"{group} is the reserved test set. Tune on {groups()}; a final "
                          "candidate may use load_vault(), which logs the check.")
    return _load(info["file"], symbols)


def load_vault(group: str, *, who: str, change: str, log: Path,
               symbols: Iterable[str] | None = None) -> dict[str, pd.DataFrame]:
    """The reserved test set. The log line is written before any price is returned."""
    info = manifest()["groups"].get(group)
    if info is None or not info["vault"]:
        raise CorpusError(f"{group!r} is not a vault group")
    if not who.strip() or not change.strip():
        raise CorpusError("say who is checking and what the change is")
    now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M")
    clean = [" ".join(x.replace("|", "/").split()) for x in (who, change)]
    with log.open("a", encoding="utf-8") as fh:
        fh.write(f"{now} | {clean[0]} | VAULT {group} | {clean[1]} | (result pending)\n")
    return _load(info["file"], symbols)


@lru_cache(maxsize=2)
def _membership(name: str, directory: Path) -> pd.DataFrame:
    return pd.read_csv(io.BytesIO(_read(name)), dtype=str, keep_default_na=False)


def universe(group: str, asof: str, n: int | None = None, *, method: str = "liquid",
             seed: int = 0) -> Universe:
    """Index members on ``asof``, picked using only what was known that day.

    ``liquid`` takes the most traded by median dollar volume over the previous
    63 bars; ``random`` draws a seeded sample, for less mega-cap bias.
    """
    if method not in ("liquid", "random"):
        raise CorpusError("method must be 'liquid' or 'random'")
    info = manifest()["groups"].get(group)
    if info is None or info["vault"] or not info["stocks"]:
        raise CorpusError(f"{group!r} has no point-in-time universe")
    day = pd.Timestamp(asof).strftime("%Y-%m-%d")
    m = _membership(info.get("membership", "membership.csv"), corpus_dir())
    m = m[(m["group"] == group) & (m["start"] <= day) & ((m["end"] == "") | (m["end"] > day))]
    table = _table(info["file"], corpus_dir())
    cut = pd.Timestamp(day, tz="UTC")
    volume: dict[str, float] = {}
    missing = []
    for member, sym in zip(m["member"], m["symbol"], strict=True):
        past = table[sym].loc[:cut] if sym in table else None
        if past is not None:
            past = past[past.index < cut]
        if (past is None or len(past) < MIN_BARS
                or cut - past.index[-1] > pd.Timedelta(days=STALE_DAYS)):
            missing.append(member)
            continue
        tail = past.tail(LIQUIDITY_DAYS)
        volume[sym] = float((tail["close"] * tail["volume"]).median())
    ranked = sorted(volume, key=lambda s: (-volume[s], s))
    if method == "random":
        ranked = sorted(volume)
        random.Random(f"{group}:{day}:{seed}").shuffle(ranked)
    picks = ranked if n is None else ranked[:n]
    return Universe(day, len(m), tuple(picks), len(volume), tuple(sorted(missing)))
