"""
Promotion policy: gate thresholds, capital ramp and demotion rules from
``config/promotion.yaml``. Strict: an unknown key or a bad number is an error
at start-up, because a typo in a gate must never silently switch it off.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import yaml

from trading_ai.governance.lifecycle import Stage, parse_stage

DEFAULT_POLICY_PATH = Path(__file__).resolve().parents[3] / "config" / "promotion.yaml"


class PolicyError(ValueError):
    """The promotion policy file is invalid."""


@dataclass(frozen=True)
class GateKey:
    key: str
    label: str
    unit: str        # days | count | ratio | number | bps
    higher_is_better: bool


GATE_KEYS: dict[str, GateKey] = {g.key: g for g in (
    GateKey("min_days", "Days in current stage", "days", True),
    GateKey("min_trades", "Trades in current stage", "count", True),
    GateKey("min_sharpe", "Sharpe ratio (out of sample)", "number", True),
    GateKey("min_psr", "Probabilistic Sharpe (confidence)", "ratio", True),
    GateKey("max_drawdown", "Worst drawdown", "ratio", False),
    GateKey("max_tracking_error", "Paper vs sim tracking error", "ratio", False),
    GateKey("max_cost_bps", "Trading costs", "bps", False),
)}

DEMOTION_KEYS = {"to", "max_drawdown", "max_daily_loss", "max_tracking_error", "min_days_for_tracking"}
TOP_KEYS = {"request_ttl_hours", "live_small_cap", "gates", "demotion"}


@dataclass(frozen=True)
class DemotionRule:
    to: Stage
    max_drawdown: float | None = None
    max_daily_loss: float | None = None
    max_tracking_error: float | None = None
    min_days_for_tracking: int = 10


@dataclass(frozen=True)
class PromotionPolicy:
    gates: Mapping[Stage, Mapping[str, float]] = field(default_factory=dict)
    demotion: Mapping[Stage, DemotionRule] = field(default_factory=dict)
    live_small_cap: float = 0.05
    request_ttl: timedelta = timedelta(hours=24)

    def gates_for(self, target: Stage) -> Mapping[str, float]:
        return self.gates.get(target, {})


def _number(where: str, value: Any, *, lo: float = 0.0, hi: float = math.inf) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise PolicyError(f"{where}: expected a number, got {value!r}")
    v = float(value)
    if not math.isfinite(v) or v < lo or v > hi:
        raise PolicyError(f"{where}: {v} is outside [{lo}, {hi}]")
    return v


def _ratio_bounds(key: str) -> tuple[float, float]:
    if key in ("min_psr", "max_drawdown", "max_daily_loss"):
        return 0.0, 1.0
    if key == "min_sharpe":
        return -10.0, 10.0
    return 0.0, math.inf


def parse_policy(raw: Any) -> PromotionPolicy:
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise PolicyError("promotion policy must be a mapping")
    unknown = set(raw) - TOP_KEYS
    if unknown:
        raise PolicyError(f"unknown keys in promotion policy: {sorted(unknown)}")

    gates: dict[Stage, dict[str, float]] = {}
    for stage_name, rules in (raw.get("gates") or {}).items():
        stage = _stage(f"gates.{stage_name}", stage_name)
        if stage is Stage.RESEARCH:
            raise PolicyError("gates.research: research is the first stage; nothing promotes into it")
        rules = rules or {}
        if not isinstance(rules, Mapping):
            raise PolicyError(f"gates.{stage_name}: expected a mapping")
        bad = set(rules) - set(GATE_KEYS)
        if bad:
            raise PolicyError(f"gates.{stage_name}: unknown gates {sorted(bad)}; known: {sorted(GATE_KEYS)}")
        gates[stage] = {k: _number(f"gates.{stage_name}.{k}", v, lo=_ratio_bounds(k)[0], hi=_ratio_bounds(k)[1])
                        for k, v in rules.items()}

    demotion: dict[Stage, DemotionRule] = {}
    for stage_name, rules in (raw.get("demotion") or {}).items():
        stage = _stage(f"demotion.{stage_name}", stage_name)
        if not isinstance(rules, Mapping) or "to" not in rules:
            raise PolicyError(f"demotion.{stage_name}: needs a 'to' stage")
        bad = set(rules) - DEMOTION_KEYS
        if bad:
            raise PolicyError(f"demotion.{stage_name}: unknown keys {sorted(bad)}")
        to = _stage(f"demotion.{stage_name}.to", rules["to"])
        if to.rank >= stage.rank:
            raise PolicyError(f"demotion.{stage_name}.to must be a lower stage than {stage_name}")
        kw: dict[str, Any] = {}
        for k in ("max_drawdown", "max_daily_loss", "max_tracking_error"):
            if k in rules:
                lo, hi = _ratio_bounds(k)
                kw[k] = _number(f"demotion.{stage_name}.{k}", rules[k], lo=lo, hi=hi)
        if "min_days_for_tracking" in rules:
            kw["min_days_for_tracking"] = int(_number(f"demotion.{stage_name}.min_days_for_tracking",
                                                      rules["min_days_for_tracking"], hi=3650))
        demotion[stage] = DemotionRule(to=to, **kw)

    cap = _number("live_small_cap", raw.get("live_small_cap", 0.05), lo=0.0, hi=1.0)
    ttl = _number("request_ttl_hours", raw.get("request_ttl_hours", 24), lo=0.25, hi=24 * 30)
    return PromotionPolicy(gates=gates, demotion=demotion, live_small_cap=cap,
                           request_ttl=timedelta(hours=ttl))


def _stage(where: str, value: Any) -> Stage:
    try:
        return parse_stage(value)
    except ValueError as exc:
        raise PolicyError(f"{where}: {exc}") from None


def load_policy(path: str | Path | None = None) -> PromotionPolicy:
    p = Path(path) if path else DEFAULT_POLICY_PATH
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    except OSError as exc:
        raise PolicyError(f"cannot read promotion policy {p}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise PolicyError(f"promotion policy {p} is not valid YAML: {exc}") from exc
    return parse_policy(raw)
