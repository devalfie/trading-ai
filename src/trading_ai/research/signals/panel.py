"""Prices laid out for scoring, and a check that a signal does not see the future."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

import pandas as pd

from trading_ai.research.data import load, universe

FIELDS = ("open", "high", "low", "close", "volume")


@dataclass(frozen=True)
class Panel:
    """``prices[field]`` and ``members`` share the same days and symbols."""

    prices: dict[str, pd.DataFrame]
    members: pd.DataFrame      # True where the symbol was in the index and had prices


def members_panel(group: str, start: str, end: str) -> Panel:
    """S&P 500 members from ``start`` to ``end``, picked again each quarter with no hindsight.

    Prices also cover the warm-up before ``start``; nothing after ``end`` is returned.
    """
    first, last = pd.Timestamp(start, tz="UTC"), pd.Timestamp(end, tz="UTC")
    picks = [first, *(d for d in pd.date_range(first, last, freq="QS") if d > first)]
    chosen = [list(universe(group, str(d.date())).symbols) for d in picks]
    symbols = sorted(set().union(*chosen))
    bars = load(group, symbols)
    prices = {f: pd.DataFrame({s: bars[s][f] for s in symbols}).sort_index().loc[:last]
              for f in FIELDS}
    # A stray date that only a few files have is not a trading day.
    real = prices["close"].notna().sum(axis=1) > 0.3 * len(symbols)
    prices = {f: x[real] for f, x in prices.items()}
    index = prices["close"].index
    members = pd.DataFrame(False, index=index, columns=symbols)
    ends = [*picks[1:], last + pd.Timedelta(days=1)]
    for a, b, names in zip(picks, ends, chosen):
        members.loc[(index >= a) & (index < b), names] = True
    return Panel(prices, members)


def future_leaks(make_signals: Callable[[dict[str, pd.DataFrame]], pd.DataFrame],
                 prices: Mapping[str, pd.DataFrame], cut: int = 60) -> int:
    """How many earlier signals change when the last ``cut`` days are removed. Should be 0."""
    whole = make_signals(dict(prices))
    short = make_signals({f: x.iloc[:-cut] for f, x in prices.items()})
    return int((whole.reindex(index=short.index, columns=short.columns) != short).to_numpy().sum())
