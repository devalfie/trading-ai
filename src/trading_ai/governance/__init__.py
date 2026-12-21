"""
Strategy promotion gates and step-up approvals (phase 3 stream G).

research → shadow → paper → live-small → live-full, one step at a time, each
through a gate on the strategy's own record, a request and a control-scope
approval; automatic demotion on breach; P&L attribution by strategy.
See docs/go-live.md.
"""

from trading_ai.governance.attribution import attribute, attribute_book
from trading_ai.governance.gates import GateResult, evaluate
from trading_ai.governance.lifecycle import Stage, mode_for, parse_stage, seed_stage
from trading_ai.governance.policy import PolicyError, PromotionPolicy, load_policy, parse_policy
from trading_ai.governance.record import FillsRecordSource, StrategyRecord, build_record
from trading_ai.governance.service import GovernanceError, GovernanceService
from trading_ai.governance.store import GovernanceStore

__all__ = [
    "FillsRecordSource", "GateResult", "GovernanceError", "GovernanceService", "GovernanceStore",
    "PolicyError", "PromotionPolicy", "Stage", "StrategyRecord", "attribute", "attribute_book",
    "build_record", "evaluate", "load_policy", "mode_for", "parse_policy", "parse_stage", "seed_stage",
]
