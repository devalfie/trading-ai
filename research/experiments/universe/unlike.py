"""Eight funds picked because they moved differently (research-log U-07).

    TRADING_CORPUS_DIR=... python research/experiments/universe/unlike.py --fx ... --irx ... \
        --random random.json

``--random`` is the JSON from ``study.py --random 24``, for the comparison.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[2] / "src")]

import study  # noqa: E402

from trading_ai.research.arena.suites import Window  # noqa: E402
from trading_ai.research.data import load  # noqa: E402


def pick(period: tuple[str, str, str, str], n: int = 8) -> tuple[str, ...]:
    """Chosen from returns before the window only."""
    _, start, _, year = period
    cut = pd.Timestamp(start, tz="UTC")
    frames = load(f"etf_{year}")
    close = pd.DataFrame({s: df["close"][df.index < cut] for s, df in frames.items()})
    close = close.loc[:, close.count() >= 200].tail(253)
    corr = close.pct_change(fill_method=None).corr().abs()
    pairs = [(corr.loc[a, b], a, b) for a in corr for b in corr if a < b]
    chosen = list(min(pairs)[1:])
    while len(chosen) < n:
        rest = [s for s in corr if s not in chosen]
        chosen.append(min(rest, key=lambda s: (corr.loc[s, chosen].mean(), s)))
    return tuple(sorted(chosen))


def one(job: tuple[str, tuple[str, ...], tuple[str, str, str, str], str, str]) -> dict[str, Any]:
    label, symbols, period, fx, irx = job
    study.window = lambda name, p: Window(p[0], p[1], p[2], symbols, f"corpus:etf_{p[3]}")
    row = study.one((label, "unlike", None, period, fx, irx))
    row.pop("daily")
    return row


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--fx", required=True)
    ap.add_argument("--irx", required=True)
    ap.add_argument("--random", required=True)
    a = ap.parse_args()
    jobs = [("unlike8", pick(p), p, a.fx, a.irx) for p in study.PERIODS]
    with ProcessPoolExecutor(max_workers=2) as pool:
        rows = list(pool.map(one, jobs))
    for r in rows:
        print(r["period"], r["symbols"], f"Sharpe {r['sharpe']:.2f} fall {r['max_dd']:.1%} "
              f"over bank {r['hedged_vs_bank']:+.2%}", r["profit_by_symbol"])
    by: dict[str, list[float]] = {}
    for r in json.loads(Path(a.random).read_text(encoding="utf-8")):
        by.setdefault(r["variant"], []).append(r["sharpe"])
    mine = statistics.mean(r["sharpe"] for r in rows)
    rnd = [statistics.mean(v) for n, v in by.items() if n.startswith("random")]
    print(f"average {mine:.2f}; beats {sum(mine > v for v in rnd)} of {len(rnd)} random lists")


if __name__ == "__main__":
    main()
