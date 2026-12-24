"""Trade the calmest large stocks instead (research-log U-04).

    TRADING_CORPUS_DIR=... python research/experiments/universe/calm.py --fx ... --irx ... --out f.json

Same windows, engine and pound figures as ``study.py``. Lists are chosen with prices from
before each window only.
"""

from __future__ import annotations

import argparse
import json
import random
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
from trading_ai.research.data import load, universe  # noqa: E402

POOL, HELD, RANDOMS = 200, 20, 16


def lists(period: tuple[str, str, str, str]) -> dict[str, tuple[str, ...]]:
    _, start, _, year = period
    group = f"stocks_{year}"
    pool = universe(group, start, POOL).symbols
    cut = pd.Timestamp(start, tz="UTC")
    swing = {s: df["close"][df.index < cut].pct_change().tail(252).std()
             for s, df in load(group, pool).items()}
    out = {"calm20": tuple(sorted(sorted(swing, key=lambda s: (swing[s], s))[:HELD]))}
    for i in range(RANDOMS):
        rng = random.Random(f"2026:{start}:{i}")
        out[f"random{i:02d}"] = tuple(sorted(rng.sample(sorted(swing), HELD)))
    return out


def one(job: tuple[str, tuple[str, ...], tuple[str, str, str, str], str, str]) -> dict[str, Any]:
    label, symbols, period, fx, irx = job
    study.window = lambda name, p: Window(p[0], p[1], p[2], symbols, f"corpus:stocks_{p[3]}")
    row = study.one((label, "calm", None, period, fx, irx))
    row.pop("daily")
    return row


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--fx", required=True)
    ap.add_argument("--irx", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    jobs = [(label, symbols, p, a.fx, a.irx)
            for p in study.PERIODS for label, symbols in lists(p).items()]
    with ProcessPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(one, jobs))
    Path(a.out).write_text(json.dumps(rows, indent=1), encoding="utf-8")
    by: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by.setdefault(r["variant"], []).append(r)
    for name, rs in by.items():
        print(name, " ".join(f"{r['period']} {r['sharpe']:5.2f} {r['max_dd']:6.1%} "
                             f"{r['exposure']:4.0%} {r['hedged_vs_bank']:+6.2%}" for r in rs))
    mean = {n: statistics.mean(r["sharpe"] for r in rs) for n, rs in by.items()}
    print("calm20 average", round(mean["calm20"], 2), "beats",
          sum(mean["calm20"] > v for n, v in mean.items() if n != "calm20"), "of", RANDOMS)


if __name__ == "__main__":
    main()
