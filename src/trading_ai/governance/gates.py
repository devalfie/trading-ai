"""
Gate evaluation: does a strategy's record meet the policy for its next stage?

Each gate is reported with its value, the requirement, which way it compares
and whether it passed, so the phone can show progress ("3 of 7 gates passed")
and exactly what is still missing. A gate whose value can't be computed (too
few days for a Sharpe, no sim record) fails: missing evidence is never a pass.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import asdict, dataclass

from trading_ai.governance.policy import GATE_KEYS
from trading_ai.governance.record import StrategyRecord


@dataclass(frozen=True)
class GateResult:
    name: str
    label: str
    value: float | None
    required: float
    comparison: str        # gte | lte
    unit: str
    passed: bool
    note: str | None = None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _sharpe(returns: list[float]) -> float | None:
    if len(returns) < 5:
        return None
    from trading_ai.backtesting.research import sharpe_ratio
    return float(sharpe_ratio(returns))


def _psr(returns: list[float]) -> float | None:
    if len(returns) < 5:
        return None
    from trading_ai.backtesting.research import probabilistic_sharpe_ratio
    return float(probabilistic_sharpe_ratio(returns))


def metric(name: str, record: StrategyRecord) -> tuple[float | None, str | None]:
    """(value, note) for one gate key."""
    if record.unpriced and name in ("min_sharpe", "min_psr", "max_drawdown"):
        return None, record.unpriced
    if name == "min_days":
        return float(record.days), None
    if name == "min_trades":
        return float(record.trades), None
    if name == "min_sharpe":
        v = _sharpe(record.returns)
        return v, None if v is not None else "needs at least 5 trading days"
    if name == "min_psr":
        v = _psr(record.returns)
        return v, None if v is not None else "needs at least 5 trading days"
    if name == "max_drawdown":
        return record.max_drawdown(), None
    if name == "max_tracking_error":
        v = record.tracking_error()
        return v, None if v is not None else record.unmatched or "no sim record to compare with"
    if name == "max_cost_bps":
        v = record.cost_bps
        return v, None if v is not None else "no trades yet"
    raise KeyError(name)


def evaluate(record: StrategyRecord, rules: Mapping[str, float]) -> list[GateResult]:
    out: list[GateResult] = []
    for name in GATE_KEYS:              # stable order, same as the policy docs
        if name not in rules:
            continue
        key = GATE_KEYS[name]
        required = float(rules[name])
        value, note = metric(name, record)
        if value is not None and not math.isfinite(value):
            value, note = None, "not a finite number"
        if value is None:
            passed = False
        elif key.higher_is_better:
            passed = value >= required
        else:
            passed = value <= required
        out.append(GateResult(name=name, label=key.label, value=value, required=required,
                              comparison="gte" if key.higher_is_better else "lte",
                              unit=key.unit, passed=passed, note=note))
    return out


def all_passed(results: list[GateResult]) -> bool:
    return all(r.passed for r in results)
