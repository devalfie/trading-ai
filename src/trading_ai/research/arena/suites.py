"""Fixed test sets. Change a suite only with the conductor: stored scores become incomparable.

A window's ``source`` says where its prices come from:

* ``tech`` / ``later``          the pinned PyPI wheels (``arena.data``)
* ``corpus:<group>``            the price corpus (``trading_ai.research.data.load``)
* ``universe:<group>:<asof>:<n>`` the ``n`` most traded index members on ``asof``,
                                picked with only what was known that day (no survivorship)
* ``vault:<group>``             the reserved final test (``load_vault``, logged first)

Arena suites stay out of the bench HOLDOUT years (2009-2013) so tuning on them
does not weaken the merge scoreboard. The corpus has no bars for 2017-11 to
2018-12 and needs ~260 bars of warm-up, so its windows start in 2006-03 and 2020-02.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from trading_ai.research.arena.data import load_prices

TECH4 = ("AAPL", "MSFT", "IBM", "GOOG")
# Broad ETFs present in every corpus group: US equity (large, tech, small), developed
# and emerging markets, long and medium Treasuries, gold, energy and tech sectors.
ETF10 = ("SPY", "QQQ", "IWM", "EFA", "EEM", "TLT", "IEF", "GLD", "XLE", "XLK")
HOLDOUT_LOG = Path("/mnt/project-files/bench/holdout-log.md")


@dataclass(frozen=True)
class Window:
    name: str
    start: str
    end: str
    symbols: tuple[str, ...] = ()   # empty for universe: sources (picked at run time)
    source: str = "tech"


@dataclass(frozen=True)
class Suite:
    name: str
    description: str
    windows: tuple[Window, ...]
    ready: bool = True


# The merge scoreboard (scripts/benchmark.py). HOLDOUT / HOLDOUT2 are never tuned on.
BENCH = Suite("bench", "Merge scoreboard: TUNE, HOLDOUT, HOLDOUT2", (
    Window("TUNE", "2001-03-13", "2008-12-31", TECH4),
    Window("HOLDOUT", "2009-01-01", "2013-02-28", TECH4),
    Window("HOLDOUT2", "2013-03-01", "2017-11-10", ("SPX", "COMP", "MSFT"), "later"),
))

SUITES: dict[str, Suite] = {s.name: s for s in (
    Suite("tech4", "Suite 1: AAPL MSFT IBM GOOG, 2001-03 to 2008-12",
          (Window("tech4", "2001-03-13", "2008-12-31", TECH4),)),
    Suite("etf", "Suite 2: 10 broad ETFs and 20 S&P 500 stocks (point in time), "
          "2006-03 to 2008-12 and 2020-02 to 2022-12", (
              Window("etf_2006_2008", "2006-03-01", "2008-12-31", ETF10, "corpus:etf_2005"),
              Window("etf_2020_2022", "2020-02-03", "2022-12-30", ETF10, "corpus:etf_2019"),
              Window("stocks_2006_2008", "2006-03-01", "2008-12-31", (),
                     "universe:stocks_2005:2006-03-01:20"),
              Window("stocks_2020_2022", "2020-02-03", "2022-12-30", (),
                     "universe:stocks_2019:2020-02-03:20"),
          )),
    Suite("crisis", "Suite 3: falls of 2001-02 (tech-4), 2007-10 to 2008-12, 2020, 2022 (ETFs)", (
        Window("crisis_2001_2002", "2001-03-13", "2002-12-31", TECH4),
        Window("crisis_2008", "2007-10-01", "2008-12-31", ETF10, "corpus:etf_2005"),
        Window("crisis_2020", "2020-02-03", "2020-12-31", ETF10, "corpus:etf_2019"),
        Window("crisis_2022", "2022-01-03", "2022-12-30", ETF10, "corpus:etf_2019"),
    )),
    Suite("locked", "Suite 4: locked holdout 2024-01 to 2026-08, conductor only, once per "
          "candidate", (
              Window("locked_etf", "2024-01-02", "2026-08-31", ETF10, "vault:vault_etf_2023"),
              Window("locked_stocks", "2024-01-02", "2026-08-31", (),
                     "vault:vault_stocks_2023:stocks_2019:2023-01-03:20"),
          )),
    BENCH,
)}
ARENA_SUITES = ("tech4", "etf", "crisis")      # the pass bar is judged on these


def resolve_symbols(w: Window) -> tuple[str, ...]:
    """The window's symbols; universe windows pick them from point-in-time membership."""
    parts = w.source.split(":")
    if parts[0] == "universe":
        from trading_ai.research.data import universe
        group, asof, n = parts[1], parts[2], int(parts[3])
        return tuple(universe(group, asof, n).symbols)
    if parts[0] == "vault" and len(parts) == 5:
        from trading_ai.research.data import universe
        return tuple(universe(parts[2], parts[3], int(parts[4])).symbols)
    return w.symbols


def window_tape(w: Window, *, vault_who: str = "", vault_change: str = "",
                vault_log: Path = HOLDOUT_LOG) -> dict[str, pd.DataFrame]:
    """All history up to the window's end (the engine warms up on the bars before it)."""
    kind, _, rest = w.source.partition(":")
    symbols = resolve_symbols(w)
    if kind in ("tech", "later"):
        src = load_prices()[kind]
        prices = {s: src[s] for s in symbols}
    elif kind in ("corpus", "universe"):
        from trading_ai.research.data import load
        prices = load(rest.split(":")[0], symbols)
    elif kind == "vault":
        from trading_ai.research.data import load_vault
        prices = load_vault(rest.split(":")[0], who=vault_who, change=vault_change,
                            log=vault_log, symbols=symbols)
    else:
        raise ValueError(f"unknown price source {w.source!r}")
    return {s: df.loc[:w.end] for s, df in prices.items() if len(df.loc[:w.end])}
