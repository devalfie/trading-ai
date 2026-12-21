"""What the arena scores: a strategies config plus ``TRADING_*`` env overrides.

A candidate file (YAML)::

    name: tsmom_core
    description: TSMOM live, composite in shadow
    strategies:            # same schema as config/strategies.yaml "strategies:" list
      - {id: tsmom, kind: tsmom, mode: live, capital_budget: 1.0, params: {}}
    env:                   # optional; applied only while this candidate runs
      TRADING_EXIT_TRAILING_PCT: "0.10"

Omit ``strategies`` to use the checked-out ``config/strategies.yaml``, or
``TRADING_AI_STRATEGIES_FILE`` when set (the
champion as of this commit), so a branch that changes engine code is scored
with ``--candidate champion``.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[4]


@dataclass(frozen=True)
class Candidate:
    name: str
    strategies: tuple[dict[str, Any], ...] | None = None   # None = repo strategies.yaml
    env: dict[str, str] = field(default_factory=dict)
    description: str = ""

    def resolved_strategies(self) -> list[dict[str, Any]]:
        if self.strategies is not None:
            return [dict(s) for s in self.strategies]
        path = os.environ.get("TRADING_AI_STRATEGIES_FILE") or ROOT / "config" / "strategies.yaml"
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        return list(raw.get("strategies", []))

    def config_hash(self) -> str:
        """Identity of the configuration (code version is recorded separately)."""
        blob = json.dumps({"strategies": self.resolved_strategies(), "env": self.env},
                          sort_keys=True, default=str)
        return hashlib.sha256(blob.encode()).hexdigest()[:12]


BUILTINS: dict[str, Candidate] = {
    "champion": Candidate("champion", description="config/strategies.yaml at this commit"),
    "tsmom_12_1": Candidate("tsmom_12_1", strategies=(
        {"id": "tsmom_12_1", "kind": "tsmom", "mode": "live", "capital_budget": 1.0,
         "params": {}},), description="12-1 time-series momentum alone (the bar to beat)"),
}


def load_candidate(ref: str) -> Candidate:
    """A built-in name or a path to a candidate YAML file."""
    if ref in BUILTINS:
        return BUILTINS[ref]
    p = Path(ref)
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    unknown = set(raw) - {"name", "description", "strategies", "env"}
    if unknown:
        raise ValueError(f"{p}: unknown keys {sorted(unknown)}")
    env = {str(k): str(v) for k, v in (raw.get("env") or {}).items()}
    bad = [k for k in env if not k.startswith("TRADING_")]
    if bad:
        raise ValueError(f"{p}: env may only set TRADING_* variables, got {bad}")
    strategies = raw.get("strategies")
    return Candidate(name=str(raw.get("name") or p.stem),
                     strategies=None if strategies is None else tuple(strategies),
                     env=env, description=str(raw.get("description") or ""))
