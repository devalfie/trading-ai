"""
trading_ai.sim
==============
Unified simulation core: backtests run the *live* engine code.

A backtest here is the production :class:`~trading_ai.engine.decision_engine.DecisionEngine`
(signal → reversal close → eligibility → risk sizing → pre-trade gate → breaker → submit
→ protective exits) driven bar by bar against :class:`SimBroker`, through the same
per-cycle function the live loop uses (:func:`run_cycle`). Backtest, paper and live
therefore produce identical orders on the same tape, which makes research results
transferable to live trading.

* :class:`SimClock` / :class:`EngineClockShim` — simulated time for the engine's
  bar-cooldown and per-day signal cap.
* :class:`SimBroker` — PaperBroker with deterministic costs, sim timestamps and a
  choice of fill timing ("close" = what the paper loop does, "next_open" = conservative).
* :func:`run_cycle` — one live-loop cycle (prices → on_bar per symbol → exits → breaker).
* :class:`SimRunner` — replays a tape and returns orders, fills and an equity curve.
"""

from trading_ai.sim.broker import FixedSlippage, SimBroker
from trading_ai.sim.clock import EngineClockShim, SimClock
from trading_ai.sim.cycle import CycleResult, run_cycle
from trading_ai.sim.runner import OrderRecord, SimResult, SimRunner

__all__ = [
    "CycleResult",
    "EngineClockShim",
    "FixedSlippage",
    "OrderRecord",
    "SimBroker",
    "SimClock",
    "SimResult",
    "SimRunner",
    "run_cycle",
]
