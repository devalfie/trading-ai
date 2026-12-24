"""What gets a forward record: the live config, its challengers and three benchmarks."""

from __future__ import annotations

from dataclasses import dataclass

from trading_ai.research.arena.candidates import BUILTINS, Candidate

COST_BPS = 7.0          # 5 bps commission + 2 bps slippage, as in the arena
TBILL_COST_BPS = 2.0    # as the paper T-bill sweep charges
# The fund, and dividend-adjusted series, the paper sweep earns by default. Fixed
# on purpose: a benchmark that changes part way through measures nothing.
TBILL = "SGOV"
INDEX = "SPY"
SCAN = "scan"           # the champion, opening only names on that day's market-scan shortlist

# A trial list, followed beside the champion to see it on prices nothing was tuned on
# (research-log U-01). It is stored apart from the arms: no orders, no part in the
# report's scores or the real-money proof. US-listed funds: Yahoo's history for the
# London (UCITS) equivalents has holes and often lacks the newest day.
SPREAD = "spread"
SPREAD_FUNDS = ("SPY", "EFA", "EEM", "IEF", "TLT", "GLD", "VNQ", "DBC")

# Random-pick control: the champion's trades, same days and sizes, but the names
# drawn from this list. Fixed before any result, so it cannot be chosen to flatter.
POOL = ("AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "BRK-B", "JPM", "V", "MA",
        "UNH", "JNJ", "LLY", "PFE", "XOM", "CVX", "PG", "KO", "PEP", "WMT",
        "COST", "HD", "MCD", "DIS", "NKE", "CAT", "HON", "IBM", "CSCO", "VZ")
PICKERS = 200
SEED = 2026


@dataclass(frozen=True)
class Benchmark:
    """A fixed mix, bought once and optionally rebalanced on a new month."""

    name: str
    weights: dict[str, float]
    rebalance_monthly: bool = False
    cost_bps: float = COST_BPS


@dataclass(frozen=True)
class TrendRule:
    """Hold the index while it closes above its average, else T-bills."""

    name: str = "trend_200"
    index: str = INDEX
    cash: str = TBILL
    days: int = 200
    cost_bps: float = COST_BPS


def benchmarks() -> list[Benchmark]:
    return [
        Benchmark("tbill", {TBILL: 1.0}, cost_bps=TBILL_COST_BPS),
        Benchmark("spy", {INDEX: 1.0}),
        Benchmark("sixty_forty", {INDEX: 0.6, "AGG": 0.4}, rebalance_monthly=True),
    ]


def engine_candidates() -> list[Candidate]:
    """``champion`` first, then ``tsmom_12_1`` and every enabled shadow strategy."""
    champion = BUILTINS["champion"]
    out = [champion, BUILTINS["tsmom_12_1"]]
    for spec in champion.resolved_strategies():
        if str(spec["id"]) in {c.name for c in out}:
            continue                     # tsmom_12_1 is also listed in the yaml
        if spec.get("enabled", True) and spec.get("mode", "shadow") == "shadow":
            solo = {**spec, "mode": "live", "capital_budget": 1.0}
            out.append(Candidate(str(spec["id"]), strategies=(solo,),
                                 description="shadow strategy, traded alone"))
    return out
