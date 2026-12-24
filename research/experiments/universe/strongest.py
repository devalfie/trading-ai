"""Let the engine open only the strongest few funds of a list (research-log U-02).

    TRADING_CORPUS_DIR=... python research/experiments/universe/strongest.py --fx ... --irx ... \
        --out results.json [--random-k 3 --seeds 20]

Same windows, engine and pound figures as ``study.py``. The gate is the forward record's own:
it silences a fund's signals unless the fund is eligible that day or already held.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[2] / "src")]

import study  # noqa: E402

from trading_ai.research.arena import engine as arena  # noqa: E402
from trading_ai.research.arena.suites import window_tape  # noqa: E402
from trading_ai.research.forward.recorder import _Gated  # noqa: E402

EIGHT = study.LISTS["multi8"]
SEVEN = tuple(s for s in EIGHT if s != "DBC")
study.LISTS["seven"] = SEVEN


def eligible(tape: dict[str, pd.DataFrame], k: int, lookback: int,
             seed: int | None) -> dict[Any, set[str]]:
    """Each day's K funds: the strongest by ``lookback``-day return known at that
    close, or (``seed`` given) K drawn at random, redrawn monthly, as a control."""
    close = pd.DataFrame({s: df["close"] for s, df in tape.items()}).sort_index()
    strength = close / close.shift(lookback) - 1
    out: dict[Any, set[str]] = {}
    for day, row in strength.iterrows():
        ranked = row.dropna()
        if seed is None:
            out[day.date()] = set(ranked.nlargest(k).index)
        else:
            rng = random.Random(f"{seed}:{day:%Y-%m}")
            out[day.date()] = set(rng.sample(sorted(ranked.index), min(k, len(ranked))))
    return out


def one(job: tuple[str, str, int, int, int | None, tuple[str, str, str, str], str, str]
        ) -> dict[str, Any]:
    label, name, k, lookback, seed, period, fx, irx = job
    original = getattr(arena, "_plain_factory", arena.engine_factory)
    arena._plain_factory = original  # type: ignore[attr-defined]
    if k:
        allowed = eligible(window_tape(study.window(name, period)), k, lookback, seed)

        def factory(symbols: list[str], strategies: list[dict[str, Any]]) -> Any:
            make = original(symbols, strategies)

            def gated(broker: Any, clock: Any) -> Any:
                engine = make(broker, clock)
                gens = engine._generators
                for sym in list(gens):
                    gens[sym] = _Gated(sym, gens[sym], allowed, broker)
                return engine
            return gated
        arena.engine_factory = factory
    else:
        arena.engine_factory = original
    row = study.one((label, name, None, period, fx, irx))
    row.pop("daily")
    return row


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--fx", required=True)
    ap.add_argument("--irx", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--random-k", type=int, default=0, help="run random gates of this size")
    ap.add_argument("--lookback", type=int, default=126)
    ap.add_argument("--seeds", type=int, default=20)
    a = ap.parse_args()
    if a.random_k:
        variants = [(f"random{s:02d}", "multi8", a.random_k, a.lookback, s)
                    for s in range(a.seeds)]
    else:
        variants = [("tech2", "tech2 (today)", 0, 0, None),
                    ("eight, ungated", "multi8", 0, 0, None),
                    ("seven, ungated", "seven", 0, 0, None)]
        variants += [(f"{n}, top {k} of {lb}d", key, k, lb, None)
                     for n, key in (("eight", "multi8"), ("seven", "seven"))
                     for k in (2, 3, 4) for lb in (126, 252)]
    jobs = [(*v, p, a.fx, a.irx) for v in variants for p in study.PERIODS]
    with ProcessPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(one, jobs))
    Path(a.out).write_text(json.dumps(rows, indent=1), encoding="utf-8")
    for r in rows:
        print(f"{r['variant']:24s}{r['period']:9s}{r['sharpe']:6.2f}{r['max_dd']:7.1%}"
              f"{r['exposure']:5.0%}{r['trades']:5d}{r['hedged_vs_bank']:+8.2%}")


if __name__ == "__main__":
    main()
