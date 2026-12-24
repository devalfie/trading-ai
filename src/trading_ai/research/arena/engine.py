"""Build the engine the way ``trading-ai run`` does and replay one window."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from trading_ai.brokers.paper import CommissionModel
from trading_ai.core.models import RiskParameters, TimeFrame
from trading_ai.research.arena.candidates import Candidate
from trading_ai.research.arena.suites import Window, window_tape
from trading_ai.runtime.service import ENGINE_BARS
from trading_ai.sim import FixedSlippage, SimRunner
from trading_ai.sim.runner import OrderRecord

CAPITAL = 100_000.0
COMMISSION_BPS = 5.0
SLIPPAGE_BPS = 2.0
WARMUP = 260          # bars of history before a window may trade
MAX_HISTORY = ENGINE_BARS


@dataclass
class WindowRun:
    window: Window
    equity: pd.Series
    orders: list[OrderRecord]
    tape: dict[str, pd.DataFrame]
    errors: list[str] = field(default_factory=list)


@contextmanager
def env_overrides(env: dict[str, str]) -> Iterator[None]:
    old = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def engine_factory(symbols: list[str], strategies: list[dict[str, Any]]) -> Any:
    """Mirror of trading_ai.main.run's engine wiring (paper account, shorts as the
    engine defaults, which is also the CLI default)."""
    from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig
    from trading_ai.engine.exits import ExitConfig, ExitManager
    from trading_ai.portfolio.overlay import PortfolioRiskOverlay
    from trading_ai.risk.limits import TradingLimits
    from trading_ai.strategies.registry import default_registry
    from trading_ai.strategies.router import build_routers

    def factory(broker: Any, clock: Any) -> Any:
        reg = default_registry()
        specs = reg.parse({"strategies": strategies})
        gens = dict(build_routers(reg, specs, symbols, account_mode="paper"))
        return DecisionEngine(
            broker=broker, signal_generators=gens,  # type: ignore[arg-type]
            risk_params=RiskParameters(),
            max_etf_position_pct=(float(os.environ["TRADING_MAX_ETF_POSITION_PCT"])
                                  if os.environ.get("TRADING_MAX_ETF_POSITION_PCT") else None),
            config=EngineConfig(paper_mode=True, trading_enabled=True,
                                primary_timeframe=TimeFrame.D1),
            initial_capital=CAPITAL, limits=TradingLimits.from_env(),
            exits=ExitManager(ExitConfig.from_env()),
            portfolio_overlay=PortfolioRiskOverlay.from_env(), clock=clock)
    return factory


def run_window(w: Window, candidate: Candidate, *, sweep_closes: pd.Series | None = None,
               **tape_kwargs: Any) -> WindowRun:
    """A fresh $100k account trading ``w`` with ``candidate``'s config.
    ``sweep_closes`` pays idle cash the paper T-bill sweep (see ``SimRunner``);
    off by default, so stored benchmark figures stay comparable.
    ``tape_kwargs`` go to ``window_tape`` (the vault's who/change)."""
    tape = window_tape(w, **tape_kwargs)
    index = sorted(set().union(*(df.index for df in tape.values())))
    start = pd.Timestamp(w.start, tz="UTC")
    warm = max(WARMUP, sum(1 for t in index if t < start))
    with env_overrides(candidate.env):
        runner = SimRunner(engine_factory(list(tape), candidate.resolved_strategies()),
                           timeframe=TimeFrame.D1, initial_capital=CAPITAL,
                           commission=CommissionModel(pct_fee=COMMISSION_BPS / 10_000),
                           slippage=FixedSlippage(bps=SLIPPAGE_BPS), fill_timing="next_open",
                           warmup_bars=warm, max_history=MAX_HISTORY,
                           sweep_closes=sweep_closes)
        res = runner.run(tape)
    equity = res.equity.astype(float)
    equity.index = pd.DatetimeIndex(equity.index)
    return WindowRun(w, equity, res.orders, tape, res.errors)
