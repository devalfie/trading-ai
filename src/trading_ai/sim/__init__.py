"""
trading_ai.sim
==============
Unified simulation core: backtests run the *live* code.

A simulation is the production :class:`~trading_ai.runtime.service.TradingService`
(``run_cycle``: fetch → ``engine.on_bar`` = ``DecisionEngine.decide()`` + breaker,
pre-trade gate and submission → protective exits → circuit breaker) replayed bar by
bar over a tape, against :class:`SimBroker`, with a :class:`SimClock` injected into
both the engine and the service. Backtest, paper and live therefore produce identical
orders on the same tape, so research results transfer to live trading.

* :class:`SimClock` — settable simulated time.
* :class:`TapeProvider` — serves history up to the simulated "now".
* :class:`SimBroker` — PaperBroker with deterministic costs, sim timestamps and fill
  timing ("close" = what paper trading does, "next_open" = conservative).
* :class:`SimRunner` — replays a tape and returns orders, the equity curve and errors.
"""

from trading_ai.sim.broker import FixedSlippage, SimBroker
from trading_ai.sim.clock import SimClock
from trading_ai.sim.runner import OrderRecord, SimResult, SimRunner, sim_service
from trading_ai.sim.tape import TapeProvider

__all__ = [
    "FixedSlippage",
    "OrderRecord",
    "SimBroker",
    "SimClock",
    "SimResult",
    "SimRunner",
    "TapeProvider",
    "sim_service",
]
