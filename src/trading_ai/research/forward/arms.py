"""What gets a forward record: the live config, its challengers and three benchmarks."""

from __future__ import annotations

from dataclasses import dataclass

from trading_ai.research.arena.candidates import BUILTINS, Candidate

COST_BPS = 7.0          # 5 bps commission + 2 bps slippage, as in the arena
TBILL_COST_BPS = 2.0    # as the paper T-bill sweep charges
# The fund, and dividend-adjusted series, the paper sweep earns by default. Fixed
# on purpose: a benchmark that changes part way through measures nothing.
TBILL = "SGOV"


@dataclass(frozen=True)
class Benchmark:
    """A fixed mix, bought once and optionally rebalanced on a new month."""

    name: str
    weights: dict[str, float]
    rebalance_monthly: bool = False
    cost_bps: float = COST_BPS


def benchmarks() -> list[Benchmark]:
    return [
        Benchmark("tbill", {TBILL: 1.0}, cost_bps=TBILL_COST_BPS),
        Benchmark("spy", {"SPY": 1.0}),
        Benchmark("sixty_forty", {"SPY": 0.6, "AGG": 0.4}, rebalance_monthly=True),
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
