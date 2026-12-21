"""Fixed test sets. Change a suite only with the conductor: stored scores become incomparable."""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from trading_ai.research.arena.data import load_prices

TECH4 = ("AAPL", "MSFT", "IBM", "GOOG")


@dataclass(frozen=True)
class Window:
    name: str
    start: str
    end: str
    symbols: tuple[str, ...]
    source: str = "tech"          # key in data.load_prices()


@dataclass(frozen=True)
class Suite:
    name: str
    description: str
    windows: tuple[Window, ...]
    ready: bool = True            # False until its data exists


# The merge scoreboard (scripts/benchmark.py). HOLDOUT / HOLDOUT2 are never tuned on.
BENCH = Suite("bench", "Merge scoreboard: TUNE, HOLDOUT, HOLDOUT2", (
    Window("TUNE", "2001-03-13", "2008-12-31", TECH4),
    Window("HOLDOUT", "2009-01-01", "2013-02-28", TECH4),
    Window("HOLDOUT2", "2013-03-01", "2017-11-10", ("SPX", "COMP", "MSFT"), "later"),
))

# Arena suite 1 is the tech-4 TUNE span, so arena work never touches the bench
# holdouts. Suites 2-4 need the real-data corpus (D1) and switch on when it lands.
SUITES: dict[str, Suite] = {s.name: s for s in (
    Suite("tech4", "Suite 1: AAPL MSFT IBM GOOG, 2001-03 to 2008-12",
          (Window("tech4", "2001-03-13", "2008-12-31", TECH4),)),
    Suite("etf", "Suite 2: broad ETFs 2005-latest (needs corpus)", (), ready=False),
    Suite("crisis", "Suite 3: 2001-02, 2008-09, 2020, 2022 (needs corpus)", (), ready=False),
    Suite("locked", "Suite 4: locked holdout, conductor only (needs corpus)", (), ready=False),
    BENCH,
)}
ARENA_SUITES = ("tech4", "etf", "crisis")      # the pass bar is judged on these


def window_tape(w: Window) -> dict[str, pd.DataFrame]:
    """All history up to the window's end (the engine warms up on the bars before it)."""
    src = load_prices()[w.source]
    return {s: src[s].loc[:w.end] for s in w.symbols}
