"""
Engine study on real prices: TUNE picks, HOLDOUT judges (swarm rules).

    python -m trading_ai.research.engine_study --csv /path/stocks.csv.gz --family all

Every run replays the bars through the live engine (``SimRunner`` →
``TradingService.run_cycle`` → ``DecisionEngine``) with the live composite and
risk settings, next-open fills and 5 + 2 bps costs. A *family* is one question
(pyramiding, entry threshold, source weights, regime weighting). Each family's
variants run on the TUNE window only; the best TUNE Sharpe is then run once on
the HOLDOUT window next to the live setting (only with ``--holdout``). HOLDOUT is
never used to choose. Swarm rule: log the candidate in
/mnt/project-files/bench/holdout-log.md *before* running ``--holdout``.
"""

from __future__ import annotations

import json
import math
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import click
import pandas as pd

from trading_ai.core.models import TimeFrame

TUNE = ("2001-03-01", "2008-12-31")
HOLDOUT = ("2009-01-01", "2013-02-28")
SYMBOLS = ("AAPL", "MSFT", "IBM", "GOOG")
WARMUP = 260

_TRENDY = {"trend": 1.5, "tsmom": 1.5, "momentum": 0.5, "stat_edge": 0.5}
_RANGY = {"trend": 0.5, "tsmom": 0.5, "momentum": 1.5, "stat_edge": 1.5}


def _weights(**over: float) -> dict[str, float]:
    from trading_ai.engine.signal_generator import DEFAULT_WEIGHTS
    w = dict(DEFAULT_WEIGHTS)
    w.update(over)
    return w


def families() -> dict[str, dict[str, dict[str, Any]]]:
    """{family: {variant: {"gen": GeneratorConfig kwargs, "engine": EngineConfig kwargs}}}."""
    live: dict[str, Any] = {"gen": {}, "engine": {}}
    srcs = ("trend", "momentum", "volume", "stat_edge", "price_action", "tsmom")
    return {
        "pyramiding": {"live (off)": live,
                       "on": {"gen": {}, "engine": {"add_to_positions": True}}},
        "threshold": {"live (0.15)": live,
                      **{f"{t:.2f}": {"gen": {"min_composite_score": t}, "engine": {}}
                         for t in (0.10, 0.20, 0.25, 0.35)}},
        "weights": {
            "live": live,
            "equal": {"gen": {"weights": {s: 0.1 for s in _weights()}}, "engine": {}},
            "trend+tsmom heavy": {"gen": {"weights": _weights(trend=0.3, tsmom=0.3)},
                                  "engine": {}},
            "adaptive off": {"gen": {"enable_adaptive_weights": False}, "engine": {}},
            **{f"drop {s}": {"gen": {"weights": _weights(**{s: 0.0})}, "engine": {}}
               for s in srcs},
        },
        "regime": {
            "live (off)": live,
            "trend-follow in trends": {"gen": {"regime_weights": {
                "trending_bull": _TRENDY, "trending_bear": _TRENDY,
                "sideways": _RANGY, "low_volatility": _RANGY}}, "engine": {}},
            "control (reversed)": {"gen": {"regime_weights": {
                "trending_bull": _RANGY, "trending_bear": _RANGY,
                "sideways": _TRENDY, "low_volatility": _TRENDY}}, "engine": {}},
        },
    }


@dataclass
class RunResult:
    family: str
    variant: str
    window: str
    sharpe: float = 0.0
    cagr: float = 0.0
    total_return: float = 0.0
    max_dd: float = 0.0
    orders: int = 0
    trades: int = 0
    profit_factor: float = 0.0
    extra: dict[str, Any] = field(default_factory=dict)


def load_tape(csv: Path, symbols: tuple[str, ...] = SYMBOLS) -> dict[str, pd.DataFrame]:
    """Long OHLCV table (Ticker, Date, OHLCV, Adj Close) → split/dividend-adjusted bars."""
    raw = pd.read_csv(csv)
    raw.columns = [c.strip().lower().replace(" ", "_") for c in raw.columns]
    tape: dict[str, pd.DataFrame] = {}
    for sym in symbols:
        df = raw[raw["ticker"].str.upper() == sym].copy()
        if df.empty:
            continue
        df.index = pd.DatetimeIndex(pd.to_datetime(df["date"], utc=True), name="timestamp")
        df = df.sort_index()
        if "adj_close" in df.columns:
            f = df["adj_close"] / df["close"]
            for c in ("open", "high", "low", "close"):
                df[c] = df[c] * f
            df["volume"] = df["volume"] / f
        tape[sym] = df[["open", "high", "low", "close", "volume"]].astype(float)
    return tape


def run_variant(tape: dict[str, pd.DataFrame], window: tuple[str, str], gen_kw: dict[str, Any],
                engine_kw: dict[str, Any], capital: float = 100_000.0) -> dict[str, Any]:
    """One live-engine replay scored on ``window`` (earlier bars are warm-up only)."""
    from loguru import logger

    from trading_ai.backtesting.research import sharpe_ratio
    from trading_ai.brokers.paper import CommissionModel
    from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig
    from trading_ai.sim import FixedSlippage, SimRunner
    from trading_ai.sim.backtest import round_trips
    from trading_ai.strategies.adapter import StrategySignalAdapter
    from trading_ai.strategies.registry import StrategySpec, default_registry

    logger.remove()
    start, end = pd.Timestamp(window[0], tz="UTC"), pd.Timestamp(window[1], tz="UTC")
    cut = {s: df.loc[:end] for s, df in tape.items()}
    cut = {s: df for s, df in cut.items() if len(df.loc[start:]) > 20}
    index = sorted(set().union(*(df.index for df in cut.values())))
    first = next(i for i, t in enumerate(index) if t >= start)
    warmup = max(WARMUP, first)
    reg = default_registry()
    spec = StrategySpec(id="composite", kind="composite",
                        params={"min_composite_score": 0.15, **gen_kw})

    def factory(broker: Any, clock: Any) -> DecisionEngine:
        gens = {s: StrategySignalAdapter(reg.build(spec, s), s) for s in cut}
        return DecisionEngine(broker, gens,  # type: ignore[arg-type]
                              config=EngineConfig(primary_timeframe=TimeFrame.D1, **engine_kw),
                              initial_capital=capital, clock=clock)

    res = SimRunner(factory, timeframe=TimeFrame.D1, initial_capital=capital,
                    commission=CommissionModel(pct_fee=0.0005), slippage=FixedSlippage(bps=2.0),
                    fill_timing="next_open", warmup_bars=warmup, max_history=400).run(cut)
    eq = res.equity.astype(float)
    eq.index = pd.DatetimeIndex(eq.index)
    rets = eq.pct_change().dropna()
    years = max((eq.index[-1] - eq.index[0]).days / 365.25, 1e-9)
    trades = round_trips(res.orders)
    wins = float(trades.loc[trades.pnl > 0, "pnl"].sum()) if len(trades) else 0.0
    losses = float(-trades.loc[trades.pnl <= 0, "pnl"].sum()) if len(trades) else 0.0
    return {
        "sharpe": float(sharpe_ratio(rets)) if len(rets) > 20 else 0.0,
        "cagr": float((eq.iloc[-1] / capital) ** (1 / years) - 1),
        "total_return": float(eq.iloc[-1] / capital - 1),
        "max_dd": float((eq / eq.cummax() - 1).min()),
        "orders": len(res.orders), "trades": int(len(trades)),
        "profit_factor": wins / losses if losses > 0 else (math.inf if wins > 0 else 0.0),
    }


def _job(args: tuple[str, str, str, dict[str, Any], dict[str, Any], str]) -> RunResult:
    family, variant, window_name, gen_kw, engine_kw, csv = args
    tape = load_tape(Path(csv))
    window = TUNE if window_name == "tune" else HOLDOUT
    return RunResult(family, variant, window_name, **run_variant(tape, window, gen_kw, engine_kw))


def run_study(csv: Path, chosen: list[str], workers: int = 4, say: Any = print,
              holdout: bool = False) -> list[RunResult]:
    fams = {k: v for k, v in families().items() if k in chosen}
    jobs = [(f, v, "tune", d["gen"], d["engine"], str(csv))
            for f, vs in fams.items() for v, d in vs.items()]
    results: list[RunResult] = []
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for r in pool.map(_job, jobs):
            say(f"TUNE    {r.family:10s} {r.variant:24s} Sharpe {r.sharpe:5.2f} "
                f"CAGR {r.cagr:+6.2%} DD {r.max_dd:6.1%} trades {r.trades}")
            results.append(r)
        if not holdout:
            return results
        hold_jobs = []
        for f, vs in fams.items():
            tuned = [r for r in results if r.family == f]
            live = next(iter(vs))
            best = max(tuned, key=lambda r: r.sharpe).variant
            for v in dict.fromkeys([live, best]):
                hold_jobs.append((f, v, "holdout", vs[v]["gen"], vs[v]["engine"], str(csv)))
        for r in pool.map(_job, hold_jobs):
            say(f"HOLDOUT {r.family:10s} {r.variant:24s} Sharpe {r.sharpe:5.2f} "
                f"CAGR {r.cagr:+6.2%} DD {r.max_dd:6.1%} trades {r.trades}")
            results.append(r)
    return results


def markdown(results: list[RunResult]) -> str:
    lines = ["| family | variant | window | Sharpe | CAGR | max DD | trades | profit factor |",
             "|---|---|---|---|---|---|---|---|"]
    for r in sorted(results, key=lambda r: (r.family, r.window != "tune", -r.sharpe)):
        lines.append(f"| {r.family} | {r.variant} | {r.window} | {r.sharpe:.2f} | {r.cagr:+.2%} "
                     f"| {r.max_dd:.1%} | {r.trades} | {r.profit_factor:.2f} |")
    return "\n".join(lines)


@click.command()
@click.option("--csv", "csv", required=True, type=click.Path(exists=True, path_type=Path))
@click.option("--family", default="all", help="pyramiding,threshold,weights,regime or all")
@click.option("--workers", default=4, show_default=True)
@click.option("--json", "json_out", type=click.Path(path_type=Path), default=None)
@click.option("--holdout", is_flag=True,
              help="Also run each family's TUNE winner on HOLDOUT (rationed: log it first)")
def main(csv: Path, family: str, workers: int, json_out: Path | None, holdout: bool) -> None:
    chosen = list(families()) if family == "all" else family.split(",")
    results = run_study(csv, chosen, workers=workers, say=click.echo, holdout=holdout)
    click.echo("\n" + markdown(results))
    if json_out:
        json_out.write_text(json.dumps([asdict(r) for r in results], indent=2,
                                       default=lambda o: None if o != o else str(o)), encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
