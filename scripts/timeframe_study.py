#!/usr/bin/env python
"""
Research only: the live engine on 1, 5, 10, 30, 60-minute and daily bars.

    python scripts/timeframe_study.py run --data DIR --out DIR --tf 60m
    python scripts/timeframe_study.py run --data DIR --out DIR --tf 5m --gate sma200

``DIR`` holds ``<SYM>_1m.pkl`` (regular session only) and ``<SYM>_1d.pkl``
(adjusted OHLCV, UTC index). Prices are not committed (public repo).

Each run replays the engine with **no costs** and saves the equity curve and
every fill. ``scripts/timeframe_report.py`` then charges any cost level to
those fills, so one replay answers "at which cost does this stop working?".
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import click
import numpy as np
import pandas as pd
from loguru import logger

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from trading_ai.brokers.paper import CommissionModel  # noqa: E402
from trading_ai.core.models import RiskParameters, SignalDirection, TimeFrame  # noqa: E402
from trading_ai.research.arena.candidates import BUILTINS  # noqa: E402
from trading_ai.sim import FixedSlippage, SimRunner  # noqa: E402

SYMBOLS = ("AAPL", "MSFT", "IBM", "GOOG", "SPY", "QQQ")
START, END = "2019-01-01", "2022-12-31"    # tuning years only (plan/swarm/README.md)
WARMUP, MAX_HISTORY = 260, 400             # same as the engine benchmark
# Calendar days requested per cycle, so every timeframe gets the full MAX_HISTORY
# bars. SimRunner's default assumes a 24-hour market: 30m and 60m stock bars got
# under 200 bars, which left the regime detector reading "unknown".
HISTORY_DAYS = 800
CAPITAL = 100_000.0
MINUTES = {"1m": 1, "5m": 5, "10m": 10, "30m": 30, "60m": 60, "1d": 1440}
# The engine only needs ``.seconds`` (cooldown) and ``.value``; 10m has no enum member.
TIMEFRAMES: dict[str, Any] = {
    "1m": TimeFrame.M1, "5m": TimeFrame.M5, "10m": SimpleNamespace(seconds=600, value="10m"),
    "30m": TimeFrame.M30, "60m": TimeFrame.H1, "1d": TimeFrame.D1,
}
AGG = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}


def load(data: Path, symbol: str, tf: str, start: str, end: str) -> pd.DataFrame:
    """Bars for one timeframe, with ``WARMUP`` (and history) bars before ``start``."""
    if tf == "1d":
        df = pd.read_pickle(data / f"{symbol}_1d.pkl")
    else:
        df = pd.read_pickle(data / f"{symbol}_1m.pkl")
        if tf != "1m":
            # Epoch-aligned buckets, like the live scheduler (runtime/scheduler.py).
            df = df.resample(f"{MINUTES[tf]}min", origin="epoch").agg(AGG).dropna()
    first = df.index.searchsorted(pd.Timestamp(start, tz="UTC"))
    stop = df.index.searchsorted(pd.Timestamp(end, tz="UTC") + pd.Timedelta(days=1))
    return df.iloc[max(0, first - MAX_HISTORY):stop]


def daily_gate(data: Path, symbol: str, kind: str) -> pd.Series:
    """date -> may a faster timeframe buy that day? Uses only earlier days' closes."""
    close = pd.read_pickle(data / f"{symbol}_1d.pkl")["close"]
    n = {"sma50": 50, "sma200": 200}[kind]
    ok = (close > close.rolling(n).mean()).shift(1, fill_value=False)
    ok.index = ok.index.date
    return ok


class Gated:
    """A slow (daily) filter over a fast signal: buys pass only while it agrees.

    Sell signals are never blocked, so exits behave as without the filter.
    """

    def __init__(self, inner: Any, allowed: pd.Series) -> None:
        self.inner, self.allowed = inner, allowed

    def generate(self, df_primary: pd.DataFrame, *args: Any, **kwargs: Any) -> Any:
        signal = self.inner.generate(df_primary, *args, **kwargs)
        if signal is None or signal.direction != SignalDirection.LONG:
            return signal
        return signal if self.allowed.get(df_primary.index[-1].date(), False) else None


def factory(symbols: list[str], tf: str, gates: dict[str, pd.Series] | None) -> Any:
    """The engine as ``trading-ai run`` wires it (mirrors research/arena/engine.py)."""
    from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig
    from trading_ai.engine.exits import ExitConfig, ExitManager
    from trading_ai.portfolio.overlay import PortfolioRiskOverlay
    from trading_ai.risk.limits import TradingLimits
    from trading_ai.strategies.registry import default_registry
    from trading_ai.strategies.router import build_routers

    def make(broker: Any, clock: Any) -> Any:
        reg = default_registry()
        specs = reg.parse({"strategies": BUILTINS["champion"].resolved_strategies()})
        gens: dict[str, Any] = dict(build_routers(reg, specs, symbols, account_mode="paper"))
        if gates:
            gens = {s: Gated(g, gates[s]) for s, g in gens.items()}
        return DecisionEngine(
            broker=broker, signal_generators=gens, risk_params=RiskParameters(),
            config=EngineConfig(paper_mode=True, trading_enabled=True,
                                primary_timeframe=TIMEFRAMES[tf]),
            initial_capital=CAPITAL, limits=TradingLimits.from_env(),
            exits=ExitManager(ExitConfig.from_env()),
            portfolio_overlay=PortfolioRiskOverlay.from_env(), clock=clock)
    return make


def replay(data: Path, symbol_list: list[str], tf: str, gate: str, start: str,
           end: str) -> dict[str, Any]:
    logger.remove()
    tape = {s: load(data, s, tf, start, end) for s in symbol_list}
    index = sorted(set().union(*(df.index for df in tape.values())))
    warm = max(WARMUP, int(np.searchsorted(pd.DatetimeIndex(index),
                                           pd.Timestamp(start, tz="UTC"))))
    gates = {s: daily_gate(data, s, gate) for s in symbol_list} if gate != "none" else None
    runner = SimRunner(factory(symbol_list, tf, gates), timeframe=TIMEFRAMES[tf],
                       initial_capital=CAPITAL, commission=CommissionModel(pct_fee=0.0),
                       slippage=FixedSlippage(bps=0.0), fill_timing="next_open",
                       warmup_bars=warm, max_history=MAX_HISTORY, history_days=HISTORY_DAYS)
    began = time.time()
    res = runner.run(tape)
    fills = pd.DataFrame(
        [vars(o) for o in res.orders if o.status in ("filled", "partial")],
        columns=["time", "symbol", "side", "quantity", "status", "price", "notes", "commission"])
    # One equity point per day keeps files small; drawdown is measured on every bar first.
    equity = res.equity.astype(float)
    equity.index = pd.DatetimeIndex(equity.index)
    return {"equity": equity, "fills": fills, "orders": len(res.orders),
            "errors": res.errors[:20], "seconds": time.time() - began,
            "bars": len(index) - warm, "start": start, "end": end, "tf": tf, "gate": gate,
            "symbols": symbol_list}


@click.group()
def cli() -> None:
    pass


@cli.command()
@click.option("--data", type=click.Path(exists=True, path_type=Path), required=True)
@click.option("--out", type=click.Path(path_type=Path), required=True)
@click.option("--tf", type=click.Choice(list(TIMEFRAMES)), required=True)
@click.option("--gate", type=click.Choice(["none", "sma50", "sma200"]), default="none")
@click.option("--symbol", "symbol_list", multiple=True, default=SYMBOLS, show_default=True)
@click.option("--start", default=START, show_default=True)
@click.option("--end", default=END, show_default=True)
@click.option("--tag", default="", help="Suffix for the output file")
def run(data: Path, out: Path, tf: str, gate: str, symbol_list: tuple[str, ...], start: str,
        end: str, tag: str) -> None:
    if start < "2019-01-01" or end > "2022-12-31":
        raise click.ClickException("only 2019-2022 may be used (data-window rules)")
    res = replay(data, list(symbol_list), tf, gate, start, end)
    out.mkdir(parents=True, exist_ok=True)
    name = f"{tf}-{gate}{tag}.pkl"
    pd.to_pickle(res, out / name)
    click.echo(f"{name}: {res['bars']} bars, {len(res['fills'])} fills, "
               f"{len(res['errors'])} errors, {res['seconds']:.0f}s")


if __name__ == "__main__":
    cli()
