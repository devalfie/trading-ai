"""
Strategy lifecycle: research → shadow → paper → live-small → live-full.

A strategy moves **up one stage at a time** and only through a gate plus an
approval. It can move **down any number of stages at once** (demotion is always
the safe direction), automatically on a breach or by hand from the phone.

The stage decides how far the engine trusts the strategy (``mode_for``):

==========  =====================  =================================================
stage       StrategyMode           meaning
==========  =====================  =================================================
research    (not run)              exists in the research log only
shadow      shadow                 runs and logs intents, never trades
paper       paper                  trades on paper accounts; shadowed on a live one
live-small  live, capped budget    may trade live, within the owner-set cap
live-full   live                   may trade live with its configured budget
==========  =====================  =================================================

A live stage never turns live trading on. The account mode (``--live``) is a
separate, deliberate owner action; on a paper account a live-stage strategy
simply trades paper.
"""

from __future__ import annotations

from enum import Enum

from trading_ai.strategies.base import StrategyMode


class Stage(str, Enum):
    RESEARCH = "research"
    SHADOW = "shadow"
    PAPER = "paper"
    LIVE_SMALL = "live-small"
    LIVE_FULL = "live-full"

    @property
    def rank(self) -> int:
        return ORDER.index(self)

    @property
    def is_live(self) -> bool:
        return self in (Stage.LIVE_SMALL, Stage.LIVE_FULL)

    @property
    def label(self) -> str:
        return LABELS[self]

    def next(self) -> Stage | None:
        i = self.rank + 1
        return ORDER[i] if i < len(ORDER) else None

    def previous(self) -> Stage | None:
        i = self.rank - 1
        return ORDER[i] if i >= 0 else None


ORDER: tuple[Stage, ...] = (Stage.RESEARCH, Stage.SHADOW, Stage.PAPER, Stage.LIVE_SMALL, Stage.LIVE_FULL)

LABELS: dict[Stage, str] = {
    Stage.RESEARCH: "Research",
    Stage.SHADOW: "Shadow",
    Stage.PAPER: "Paper",
    Stage.LIVE_SMALL: "Live (small)",
    Stage.LIVE_FULL: "Live (full)",
}


def parse_stage(value: str | Stage) -> Stage:
    if isinstance(value, Stage):
        return value
    v = str(value).strip().lower().replace("_", "-")  # YAML keys use live_small
    try:
        return Stage(v)
    except ValueError:
        raise ValueError(f"unknown stage {value!r}; expected one of {[s.value for s in ORDER]}") from None


def mode_for(stage: Stage) -> StrategyMode | None:
    """The StrategyMode the router should give a strategy at ``stage`` (None = don't run it)."""
    if stage is Stage.RESEARCH:
        return None
    if stage is Stage.SHADOW:
        return StrategyMode.SHADOW
    if stage is Stage.PAPER:
        return StrategyMode.PAPER
    return StrategyMode.LIVE


def seed_stage(mode: StrategyMode, enabled: bool = True) -> Stage:
    """
    First stage for a strategy that governance has not seen before, from its
    ``config/strategies.yaml`` mode. **Nothing is seeded into a live stage**: a
    strategy configured ``live`` starts at paper, because it has not passed a live
    gate yet. (On today's paper accounts that changes nothing.)
    """
    if not enabled:
        return Stage.RESEARCH
    if mode is StrategyMode.SHADOW:
        return Stage.SHADOW
    return Stage.PAPER


def capped_budget(stage: Stage, budget: float, live_small_cap: float) -> float:
    """Capital budget the engine may use at ``stage``: live-small is capped by the owner."""
    if stage is Stage.LIVE_SMALL:
        return min(budget, live_small_cap)
    return budget
