"""
What the engine trades on one fixed, made-up price tape, so two sets of library
versions can be compared (.github/workflows/newest-versions.yml).

    python replay_fingerprint.py out.json
    python replay_fingerprint.py --compare locked.json newest.json
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd


def tape() -> dict[str, pd.DataFrame]:
    index = pd.date_range("2015-01-02", periods=900, freq="B", tz="UTC")
    out = {}
    for seed, symbol in enumerate(("AAA", "BBB", "CCC", "DDD")):
        rng = np.random.RandomState(seed)   # its stream never changes between NumPy versions
        close = 100 * np.exp(np.cumsum(rng.normal(0.0006, 0.015, len(index))))
        opening = close * (1 + rng.normal(0, 0.004, len(index)))
        out[symbol] = pd.DataFrame(
            {"open": opening,
             "high": np.maximum(opening, close) * (1 + np.abs(rng.normal(0, 0.006, len(index)))),
             "low": np.minimum(opening, close) * (1 - np.abs(rng.normal(0, 0.006, len(index)))),
             "close": close,
             "volume": rng.randint(100_000, 1_000_000, len(index)).astype(float)},
            index=index)
    return out


def replay() -> dict[str, list]:
    from loguru import logger

    from trading_ai.research.arena.candidates import BUILTINS
    from trading_ai.research.arena.engine import CAPITAL, engine_factory
    from trading_ai.sim import SimRunner

    logger.remove()
    bars = tape()
    champion = BUILTINS["champion"]
    result = SimRunner(engine_factory(list(bars), champion.resolved_strategies()),
                       initial_capital=CAPITAL, fill_timing="next_open",
                       warmup_bars=260).run(bars)
    return {
        "orders": [[str(o.time), o.symbol, o.side, round(o.quantity, 4), o.status]
                   for o in result.orders],
        "equity": [round(float(v), 2) for v in result.equity],
        "errors": result.errors,
    }


def compare(locked: dict[str, list], newest: dict[str, list]) -> int:
    changed = [key for key in locked if locked[key] != newest[key]]
    print(f"locked:  {len(locked['orders'])} orders, final equity {locked['equity'][-1]}")
    print(f"newest:  {len(newest['orders'])} orders, final equity {newest['equity'][-1]}")
    if changed:
        print(f"The newest library versions CHANGE the engine's {', '.join(changed)}.")
    else:
        print("Same orders, equity and errors.")
    return 1 if changed else 0


if __name__ == "__main__":
    if sys.argv[1] == "--compare":
        sys.exit(compare(*(json.loads(Path(p).read_text(encoding="utf-8")) for p in sys.argv[2:4])))
    Path(sys.argv[1]).write_text(json.dumps(replay()), encoding="utf-8")
