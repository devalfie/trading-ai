#!/usr/bin/env python
"""
Strategy tournament through the live engine (WS2 sim core).

    python scripts/sim_tournament.py --symbols SPY,QQQ,GLD,TLT --start 2015-01-01
    TRADING_AI_DATA_PROVIDER=alpaca python scripts/sim_tournament.py ...

Unlike ``strategy_tournament.py`` (legacy Backtester), every contender here
trades through ``TradingService.run_cycle`` → ``DecisionEngine`` with the live
risk manager, pre-trade gate, cooldown, daily cap, protective exits and costs,
so the numbers describe what the bot would actually do.

The tape is split in time: composite thresholds are *chosen* on the first part
(in-sample) and every contender is *scored* on the rest (out-of-sample). The
deflated Sharpe charges each score for every configuration tried.
Paste the scoreboard into docs/research-log.md.
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import click
import numpy as np
import pandas as pd
from loguru import logger

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from trading_ai.backtesting.research import deflated_sharpe_ratio, sharpe_ratio  # noqa: E402
from trading_ai.brokers.paper import CommissionModel  # noqa: E402
from trading_ai.core.models import TimeFrame  # noqa: E402
from trading_ai.data import default_provider  # noqa: E402
from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig  # noqa: E402
from trading_ai.sim import FixedSlippage, SimRunner  # noqa: E402
from trading_ai.strategies.adapter import StrategySignalAdapter  # noqa: E402
from trading_ai.strategies.registry import StrategySpec, default_registry  # noqa: E402

BASELINES: dict[str, dict[str, Any]] = {
    "ma_cross_20_50": {"kind": "ma_cross", "params": {"fast": 20, "slow": 50}},
    "rsi_reversion":  {"kind": "rsi_reversion", "params": {}},
    "tsmom_12_1":     {"kind": "tsmom", "params": {}},
}


def _score(equity: pd.Series, n_trials: int) -> dict[str, float]:
    rets = equity.pct_change().dropna()
    if len(rets) < 20:
        return {"ret": 0.0, "sharpe": 0.0, "dsr": 0.0, "dd": 0.0}
    dd = float((equity / equity.cummax() - 1).min())
    return {"ret": float(equity.iloc[-1] / equity.iloc[0] - 1), "sharpe": sharpe_ratio(rets),
            "dsr": deflated_sharpe_ratio(rets, n_trials=n_trials), "dd": dd}


def _run(tape: dict[str, pd.DataFrame], spec: StrategySpec, warmup: int,
         commission_bps: float, slippage_bps: float, timing: str) -> tuple[pd.Series, int]:
    reg = default_registry()

    def factory(broker, clock):
        gens = {s: StrategySignalAdapter(reg.build(spec, s), s) for s in tape}
        return DecisionEngine(broker, gens, config=EngineConfig(primary_timeframe=TimeFrame.D1),
                              initial_capital=100_000, clock=clock)

    runner = SimRunner(factory, commission=CommissionModel(pct_fee=commission_bps / 10_000),
                       slippage=FixedSlippage(bps=slippage_bps), fill_timing=timing,  # type: ignore[arg-type]
                       warmup_bars=warmup, max_history=400)
    res = runner.run(tape)
    return res.equity, len(res.orders)


@click.command()
@click.option("--symbols", default="SPY,QQQ,GLD,TLT", show_default=True)
@click.option("--start", default="2015-01-01", show_default=True)
@click.option("--end", default=None)
@click.option("--thresholds", default="0.10,0.15,0.25,0.35", show_default=True,
              help="Composite min_composite_score values to choose from in-sample")
@click.option("--oos-frac", default=0.5, show_default=True)
@click.option("--warmup", default=260, show_default=True)
@click.option("--commission-bps", default=5.0, show_default=True)
@click.option("--slippage-bps", default=2.0, show_default=True)
@click.option("--timing", type=click.Choice(["close", "next_open"]), default="next_open",
              show_default=True)
def main(symbols: str, start: str, end: str | None, thresholds: str, oos_frac: float,
         warmup: int, commission_bps: float, slippage_bps: float, timing: str) -> None:
    logger.remove()
    logger.add(sys.stderr, level="ERROR")
    syms = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    provider = default_provider(cache_ttl_seconds=3600, disk_cache=True)
    t0 = datetime.fromisoformat(start)
    t1 = datetime.fromisoformat(end) if end else datetime.utcnow()
    tape = {s: provider.get_bars(s, TimeFrame.D1, start=t0, end=t1) for s in syms}
    tape = {s: df for s, df in tape.items() if len(df) > warmup + 100}
    if not tape:
        raise click.ClickException("no symbol has enough bars")
    index = sorted(set().union(*(df.index for df in tape.values())))
    split = index[int(len(index) * (1 - oos_frac))]
    # Out-of-sample runs see in-sample bars only as warm-up history.
    oos_warm = max(warmup, sum(1 for t in index if t < split))

    ths = [float(x) for x in thresholds.split(",")]
    n_trials = len(ths) + len(BASELINES)
    args = (commission_bps, slippage_bps, timing)

    click.echo(f"In-sample: choosing composite threshold from {ths} ...")
    is_scores = {}
    for th in ths:
        spec = StrategySpec(id=f"composite_{th}", kind="composite",
                            params={"min_composite_score": th})
        eq, n = _run({s: df.loc[:split] for s, df in tape.items()}, spec, warmup, *args)
        is_scores[th] = _score(eq, n_trials)["sharpe"]
        click.echo(f"  threshold {th:.2f}: IS Sharpe {is_scores[th]:.2f}, orders {n}")
    best = max(is_scores, key=lambda k: is_scores[k])

    contenders = {f"composite_{best:.2f} (IS pick)": {"kind": "composite",
                                                      "params": {"min_composite_score": best}},
                  "composite_0.15 (live)": {"kind": "composite",
                                            "params": {"min_composite_score": 0.15}},
                  **BASELINES}
    rows = []
    for name, d in contenders.items():
        spec = StrategySpec(id=name.split()[0], kind=d["kind"], params=d["params"])
        eq, n = _run(tape, spec, oos_warm, *args)
        rows.append((name, _score(eq, n_trials), n))
    hold = []
    for df in tape.values():
        oos = df.loc[split:]["close"]
        hold.append(float(oos.iloc[-1] / oos.iloc[0] - 1))

    click.echo(f"\nOOS scoreboard (live engine via sim) — {len(tape)} symbols, "
               f"OOS from {pd.Timestamp(split).date()}, fills={timing}, "
               f"costs={commission_bps:g}+{slippage_bps:g} bps, DSR trials={n_trials}")
    click.echo(f"{'strategy':26s} {'return':>8s} {'Sharpe':>7s} {'DSR':>5s} {'max DD':>7s} "
               f"{'orders':>6s}")
    for name, s, n in sorted(rows, key=lambda r: -r[1]["sharpe"]):
        click.echo(f"{name:26s} {s['ret']:+8.1%} {s['sharpe']:7.2f} {s['dsr']:5.2f} "
                   f"{s['dd']:7.1%} {n:6d}")
    click.echo(f"{'equal-weight buy & hold':26s} {float(np.mean(hold)):+8.1%}")


if __name__ == "__main__":
    main()
