"""
Portfolio risk overlay: the one call the live engine needs.

Today ``DecisionEngine`` sizes each signal on its own. ``review()`` looks at
one proposed order against the *whole* book and returns the largest
quantity (≤ the proposed one) that keeps every book-level limit:

* per-symbol, per-sector and per-correlation-cluster caps, gross and net
  (from :class:`PortfolioConstraints`);
* the book's ex-ante volatility at or below ``target_vol``.

It only ever shrinks or blocks an order; it never enlarges one and never
touches existing positions. Orders that reduce an existing position always
pass, so risk can always be cut. With no return history the correlation and
vol checks are skipped (the static caps still apply).

Wiring (conductor): in ``DecisionEngine.decide`` after the risk manager
approves, call ``overlay.review(order, price, portfolio, returns)`` and use
``result.quantity`` (or skip when ``result.blocked``).
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field

import pandas as pd

from trading_ai.core.models import Order, OrderSide, PortfolioSnapshot
from trading_ai.portfolio.constraints import PortfolioConstraints, SectorMap
from trading_ai.portfolio.rebalancer import current_weights
from trading_ai.portfolio.risk_model import RiskModel

_EPS = 1e-12


@dataclass(frozen=True)
class OverlayResult:
    quantity: float
    proposed: float
    reason: str = ""
    binding: str = ""       # which limit bound ("" = none)

    @property
    def blocked(self) -> bool:
        return self.quantity <= 0

    @property
    def modified(self) -> bool:
        return 0 < self.quantity < self.proposed


@dataclass
class PortfolioRiskOverlay:
    constraints: PortfolioConstraints = field(default_factory=PortfolioConstraints)
    sectors: SectorMap | None = None
    target_vol: float | None = 0.12
    halflife: float = 30.0
    min_history: int = 30          # bars of paired returns needed for corr/vol checks
    fractional: bool = False

    def review(self, order: Order, price: float, portfolio: PortfolioSnapshot,
               returns: pd.DataFrame | None = None,
               prices: Mapping[str, float] | None = None) -> OverlayResult:
        proposed = float(order.quantity)
        if proposed <= 0 or price <= 0 or portfolio.equity <= 0:
            return OverlayResult(0.0, proposed, "nothing to review")
        equity = portfolio.equity
        sym = order.symbol
        weights = current_weights(portfolio.positions, equity, prices)
        w0 = weights.get(sym, 0.0)
        sign = 1.0 if order.side == OrderSide.BUY else -1.0
        dw = sign * proposed * price / equity
        w1 = w0 + dw

        # Reducing (or flattening) an existing position always passes. A trade
        # that crosses through zero is judged on the new opposite position.
        if abs(w1) <= abs(w0) + _EPS and w0 * w1 >= 0:
            return OverlayResult(proposed, proposed, "reduces exposure")

        model = self._model(returns, set(weights) | {sym})
        corr = model.corr if model is not None else None
        others = {s: w for s, w in weights.items() if s != sym}

        limit, binding = self._max_abs_weight(sym, sign, others, corr)
        allowed_abs = min(abs(w1), limit)
        if model is not None and self.target_vol is not None and sym in model:
            held_same_side = abs(w0) if w0 * sign > 0 else 0.0
            vol_abs = self._vol_cap(model, others, sym, sign, allowed_abs, held_same_side)
            if vol_abs < allowed_abs - _EPS:
                allowed_abs, binding = vol_abs, "target_vol"

        # Translate back to an order size from the current position.
        new_w = sign * max(allowed_abs, 0.0)
        qty = (new_w - w0) * equity / price * sign
        qty = max(0.0, min(proposed, qty))
        # Always round down: to whole shares, or to the risk manager's four decimals.
        step = 10_000 if self.fractional else 1
        qty = math.floor(qty * step + 1e-6) / step
        if qty >= proposed - 1e-9:
            return OverlayResult(proposed, proposed)
        if qty <= 0:
            return OverlayResult(0.0, proposed, f"portfolio limit: {binding}", binding)
        return OverlayResult(qty, proposed, f"reduced by portfolio limit: {binding}", binding)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> PortfolioRiskOverlay | None:
        """Build from ``TRADING_PORTFOLIO_*`` variables; ``None`` when disabled.

        TRADING_PORTFOLIO_ENABLED (default false), _MAX_WEIGHT (0.10),
        _MAX_SECTOR (0.30), _MAX_CLUSTER (0.15), _CORR_THRESHOLD (0.80),
        _MAX_GROSS (1.0), _MAX_NET (1.0), _TARGET_VOL (0.12; 0 = off),
        _SECTORS_FILE (config/sectors.yaml), _ALLOW_SHORT (false),
        _FRACTIONAL (true; false floors every order to
        whole shares, which blocks nearly all of them on a small account).
        """
        import os

        e = os.environ if env is None else env

        def flag(name: str, default: bool) -> bool:
            raw = e.get(f"TRADING_PORTFOLIO_{name}")
            return default if raw is None else raw.strip().lower() in ("1", "true", "yes", "on")

        def num(name: str, default: float) -> float:
            raw = e.get(f"TRADING_PORTFOLIO_{name}")
            return default if raw is None or raw.strip() == "" else float(raw)

        if not flag("ENABLED", False):
            return None
        constraints = PortfolioConstraints(
            max_weight=num("MAX_WEIGHT", 0.10), max_sector_weight=num("MAX_SECTOR", 0.30),
            max_cluster_weight=num("MAX_CLUSTER", 0.15),
            corr_threshold=num("CORR_THRESHOLD", 0.80), max_gross=num("MAX_GROSS", 1.0),
            max_net=num("MAX_NET", 1.0), allow_short=flag("ALLOW_SHORT", False))
        target = num("TARGET_VOL", 0.12)
        return cls(constraints=constraints,
                   sectors=SectorMap.load(e.get("TRADING_PORTFOLIO_SECTORS_FILE") or None),
                   target_vol=target if target > 0 else None,
                   fractional=flag("FRACTIONAL", True))

    # ── helpers ──────────────────────────────────────────────
    def _model(self, returns: pd.DataFrame | None, symbols: set[str]) -> RiskModel | None:
        if returns is None or returns.empty:
            return None
        cols = [c for c in returns.columns if c in symbols]
        if not cols:
            return None
        r = returns[cols].dropna(how="any")
        if len(r) < self.min_history:
            return None
        return RiskModel.from_returns(r, halflife=self.halflife)

    def _max_abs_weight(self, sym: str, sign: float, others: Mapping[str, float],
                        corr: pd.DataFrame | None) -> tuple[float, str]:
        c = self.constraints
        if sign < 0 and not c.allow_short:
            return 0.0, "shorting not allowed"
        caps: list[tuple[float, str]] = [(c.max_weight, "max_weight")]
        book = {**others, sym: sign}       # placeholder weight for group membership
        for label, members, cap in c.groups(book, self.sectors, corr):
            if sym in members:
                used = sum(abs(others.get(m, 0.0)) for m in members if m != sym)
                caps.append((cap - used, label))
        caps.append((c.max_gross - sum(abs(v) for v in others.values()), "max_gross"))
        net_others = sum(others.values())
        caps.append((c.max_net - sign * net_others, "max_net"))
        limit, label = min(caps, key=lambda t: t[0])
        return max(limit, 0.0), label

    def _vol_cap(self, model: RiskModel, others: Mapping[str, float], sym: str,
                 sign: float, upper: float, current_abs: float) -> float:
        """Largest |w_sym| ≤ upper keeping book vol ≤ target (bisection).

        If the book is already over target without the new exposure, only the
        current position size is allowed (no adding).
        """
        assert self.target_vol is not None
        known = {s: w for s, w in others.items() if s in model}

        def vol(a: float) -> float:
            return model.portfolio_vol({**known, sym: sign * a})

        if vol(upper) <= self.target_vol:
            return upper
        lo = min(current_abs, upper)
        if vol(lo) > self.target_vol:
            return lo
        hi = upper
        for _ in range(60):
            mid = (lo + hi) / 2
            if vol(mid) <= self.target_vol:
                lo = mid
            else:
                hi = mid
        return lo
