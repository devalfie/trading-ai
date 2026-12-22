"""Yardsticks worked out from the record itself. Pure: no I/O.

* An index fund plus cash, mixed so its worst fall matches the engine's.
* Random pickers: the engine's trades, same days and sizes, other names.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence

import numpy as np
import pandas as pd

from trading_ai.research.forward.book import Book, DayRecord, next_open, replay
from trading_ai.runtime.calendar import MarketCalendar


def worst_fall(returns: np.ndarray) -> float:
    equity = np.concatenate([[1.0], np.cumprod(1 + returns)])
    return float((equity / np.maximum.accumulate(equity) - 1).min())


def index_and_cash(index: pd.Series, cash: pd.Series,
                   target: float) -> tuple[float, pd.Series]:
    """The share of ``index`` (rebalanced daily, rest in ``cash``) whose worst
    fall equals ``target`` (a negative number), capped at all index."""
    cash = cash.reindex(index.index).fillna(0.0)

    def mix(weight: float) -> pd.Series:
        return weight * index + (1 - weight) * cash

    low, high = 0.0, 1.0
    if worst_fall(mix(1.0).to_numpy()) >= target:
        return 1.0, mix(1.0)
    for _ in range(40):
        middle = (low + high) / 2
        if worst_fall(mix(middle).to_numpy()) < target:
            high = middle
        else:
            low = middle
    return low, mix(low)


def _draw(seed: int, trial: int, day: str, symbol: str, choices: Sequence[str]) -> str:
    """Decided by the record alone, so nobody can redraw until it looks good."""
    digest = hashlib.sha256(f"{seed}:{trial}:{day}:{symbol}".encode()).digest()
    return choices[int.from_bytes(digest[:8], "big") % len(choices)]


def random_pickers(records: Sequence[DayRecord], calendar: MarketCalendar, arm: str,
                   n: int) -> Book:
    """Accounts ``r0..`` that trade when and as much as ``arm`` did, in random names."""
    stand_ins: list[dict[str, str]] = [{} for _ in range(n)]     # real name -> drawn name
    copies, last = [], None
    for rec in records:
        orders = rec.arms.get(arm, {}).get("orders", [])
        usable = (last is None or rec.asof > last) \
            and rec.written_at < next_open(calendar, rec.asof)
        last = rec.asof if last is None else max(last, rec.asof)
        arms = {}
        if arm in rec.arms:
            for trial, names in enumerate(stand_ins):
                copied = []
                for order in orders if usable else []:
                    real, weight = order["symbol"], float(order["weight"])
                    if weight == 0:
                        if real in names:
                            copied.append({"symbol": names.pop(real), "weight": 0.0})
                        continue
                    if real not in names:
                        free = [s for s in rec.pool
                                if s in rec.bars and s not in names.values()]
                        if not free:
                            continue
                        names[real] = _draw(rec.seed, trial, rec.asof.isoformat(), real, free)
                    copied.append({"symbol": names[real], "weight": weight})
                arms[f"r{trial}"] = {"cost_bps": rec.arms[arm].get("cost_bps", 0.0),
                                     "orders": copied}
        copies.append(DayRecord(rec.asof, rec.written_at, arms, rec.bars, rec.source))
    return replay(copies, calendar)
