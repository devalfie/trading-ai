"""Score a signal idea the same way every time, and allow for luck across all ideas.

See docs/signal-testing.md.
"""

from trading_ai.research.signals.panel import Panel, future_leaks, members_panel
from trading_ai.research.signals.register import Idea, Pooled, pool, read_register
from trading_ai.research.signals.scoring import (
    TUNING,
    Checks,
    Score,
    Weighted,
    hold_after,
    score_held,
    score_signals,
    self_check,
)

__all__ = [
    "TUNING", "Checks", "Idea", "Panel", "Pooled", "Score", "Weighted", "future_leaks",
    "hold_after", "members_panel", "pool", "read_register", "score_held", "score_signals",
    "self_check",
]
