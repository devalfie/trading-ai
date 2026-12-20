"""
Allocator: intents from every strategy → one target weight per symbol.

Pipeline (each step is optional and shown in ``Allocation.steps``):

1. **Net the votes.** Each intent counts ``±conviction × capital_budget`` of
   its strategy; votes on one symbol add up (a long and a short cancel).
2. **Base size.** ``equal``: ``max_weight × score``. ``inverse_vol``: the
   same, scaled by ``reference_vol / symbol_vol`` so a symbol twice as
   volatile gets half the weight.
3. **Kelly cap.** If trade stats are given for a symbol, its weight is capped
   at the fractional-Kelly figure from ``risk.position_sizer.kelly_fraction``
   (itself hard-capped at 5%).
4. **Constraints.** ``PortfolioConstraints.project`` (per symbol, sector,
   correlation cluster, gross, net).
5. **Volatility target.** If the book's ex-ante vol exceeds ``target_vol``,
   everything scales down to hit it. It never scales *up* by default
   (``max_scale = 1``): raising risk appetite is the owner's call.

Weights are signed fractions of equity.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from trading_ai.core.models import SignalDirection
from trading_ai.portfolio.constraints import PortfolioConstraints, SectorMap
from trading_ai.portfolio.risk_model import RiskModel
from trading_ai.risk.position_sizer import kelly_fraction
from trading_ai.strategies.base import TargetIntent


@dataclass(frozen=True)
class TradeStats:
    """Closed-trade statistics for the Kelly cap (avg_loss is positive)."""

    win_rate: float
    avg_win: float
    avg_loss: float


@dataclass(frozen=True)
class Allocation:
    weights: dict[str, float]
    ex_ante_vol: float | None = None
    vol_scale: float = 1.0
    steps: dict[str, dict[str, float]] = field(default_factory=dict)

    @property
    def gross(self) -> float:
        return sum(abs(v) for v in self.weights.values())

    @property
    def net(self) -> float:
        return sum(self.weights.values())


@dataclass
class Allocator:
    constraints: PortfolioConstraints = field(default_factory=PortfolioConstraints)
    sectors: SectorMap | None = None
    method: str = "inverse_vol"         # "equal" | "inverse_vol"
    target_vol: float | None = 0.12     # annualised book vol; None = off
    reference_vol: float = 0.20         # symbol vol that earns the full base size
    max_scale: float = 1.0              # vol-target never levers beyond this
    kelly_mult: float = 0.25
    budgets: Mapping[str, float] = field(default_factory=dict)  # strategy_id → budget

    def __post_init__(self) -> None:
        if self.method not in ("equal", "inverse_vol"):
            raise ValueError(f"unknown allocation method {self.method!r}")
        if self.target_vol is not None and self.target_vol <= 0:
            raise ValueError("target_vol must be > 0 or None")
        if self.reference_vol <= 0 or self.max_scale <= 0:
            raise ValueError("reference_vol and max_scale must be > 0")

    # ── step 1 ───────────────────────────────────────────────
    def scores(self, intents: Iterable[TargetIntent]) -> dict[str, float]:
        """Net signed vote per symbol, clipped to [-1, 1]."""
        out: dict[str, float] = {}
        for it in intents:
            if it.direction == SignalDirection.LONG:
                sign = 1.0
            elif it.direction == SignalDirection.SHORT:
                sign = -1.0
            else:
                continue
            budget = float(self.budgets.get(it.strategy_id, 1.0))
            out[it.symbol] = out.get(it.symbol, 0.0) + sign * it.conviction * budget
        return {s: max(-1.0, min(1.0, v)) for s, v in out.items()}

    # ── full pipeline ────────────────────────────────────────
    def allocate(self, intents: Iterable[TargetIntent], risk: RiskModel | None = None,
                 stats: Mapping[str, TradeStats] | None = None) -> Allocation:
        steps: dict[str, dict[str, float]] = {}
        scores = self.scores(intents)
        steps["scores"] = dict(scores)

        base: dict[str, float] = {}
        for sym, score in scores.items():
            w = score * self.constraints.max_weight
            if self.method == "inverse_vol" and risk is not None and sym in risk:
                sym_vol = risk.vol(sym)
                w *= min(self.reference_vol / sym_vol, 1.0) if sym_vol > 0 else 1.0
            base[sym] = w
        steps["base"] = dict(base)

        if stats:
            for sym, st in stats.items():
                if sym in base:
                    cap = kelly_fraction(st.win_rate, st.avg_win, st.avg_loss, self.kelly_mult)
                    if abs(base[sym]) > cap:
                        base[sym] = cap if base[sym] > 0 else -cap
            steps["kelly"] = dict(base)

        corr = risk.corr if risk is not None else None
        weights = self.constraints.project(base, sectors=self.sectors, corr=corr)
        steps["constrained"] = dict(weights)

        vol: float | None = None
        scale = 1.0
        if risk is not None and not risk.cov.empty:
            known = {s: w for s, w in weights.items() if s in risk}
            vol = risk.portfolio_vol(known)
            if self.target_vol is not None and vol > 0:
                scale = min(self.target_vol / vol, self.max_scale)
                if scale > 1.0:
                    # Scaling up may only use headroom the constraints leave.
                    weights = self.constraints.project(
                        {s: w * scale for s, w in weights.items()},
                        sectors=self.sectors, corr=corr)
                else:
                    weights = {s: w * scale for s, w in weights.items()}
                vol = risk.portfolio_vol({s: w for s, w in weights.items() if s in risk})
        steps["final"] = dict(weights)
        return Allocation(weights=weights, ex_ante_vol=vol, vol_scale=scale, steps=steps)
