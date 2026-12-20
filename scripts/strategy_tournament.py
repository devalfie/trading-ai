#!/usr/bin/env python
"""
Score every strategy kind on the same symbols, windows and costs.

    python scripts/strategy_tournament.py --symbols SPY,QQQ,AAPL,MSFT,GLD,TLT --start 2012-01-01
    TRADING_AI_DATA_PROVIDER=alpaca python scripts/strategy_tournament.py ...

Each strategy is wrapped in ``StrategySignalAdapter`` and run through the
multi-symbol walk-forward harness (next-bar fills, commission, spread,
slippage). The deflated Sharpe charges every strategy for the whole
tournament (n_trials = number of strategies × --prior-trials).
Paste the scoreboard into docs/research-log.md.
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

import click

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from trading_ai.backtesting.backtester import BacktestConfig  # noqa: E402
from trading_ai.backtesting.research import run_research  # noqa: E402
from trading_ai.data import default_provider  # noqa: E402
from trading_ai.strategies.adapter import StrategySignalAdapter  # noqa: E402
from trading_ai.strategies.registry import StrategySpec, default_registry  # noqa: E402

CONTENDERS: dict[str, dict] = {
    "composite":      {"kind": "composite", "params": {"min_composite_score": 0.15}},
    "ma_cross_20_50": {"kind": "ma_cross", "params": {"fast": 20, "slow": 50}},
    "rsi_reversion":  {"kind": "rsi_reversion", "params": {}},
    "tsmom_12_1":     {"kind": "tsmom", "params": {}},
}


@click.command()
@click.option("--symbols", default="SPY,QQQ,AAPL,MSFT,GLD,TLT", show_default=True)
@click.option("--start", default="2012-01-01", show_default=True)
@click.option("--end", default=None)
@click.option("--periods", default=4, show_default=True)
@click.option("--sizing", type=click.Choice(["risk", "vol_target"]), default="risk", show_default=True,
              help="risk = the live engine's sizing (live-engine replay); vol_target = legacy simulator only")
@click.option("--only", default="", help="Comma-separated contender names")
@click.option("--prior-trials", default=1, show_default=True,
              help="Configurations tried before this tournament, per strategy")
def main(symbols: str, start: str, end: str | None, periods: int, sizing: str,
         only: str, prior_trials: int) -> None:
    syms = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    chosen = {k: v for k, v in CONTENDERS.items() if not only or k in only.split(",")}
    reg = default_registry()
    provider = default_provider(cache_ttl_seconds=3600, disk_cache=True)
    cfg = BacktestConfig(engine="legacy" if sizing == "vol_target" else "live", sizing_mode=sizing)
    n_trials = len(chosen) * max(1, prior_trials)

    rows = []
    for name, spec_d in chosen.items():
        spec = StrategySpec(id=name, kind=spec_d["kind"], params=spec_d["params"])

        def factory(sym: str, spec: StrategySpec = spec):
            return StrategySignalAdapter(reg.build(spec, sym), sym)

        res = run_research(syms, provider, start=datetime.fromisoformat(start),
                           end=datetime.fromisoformat(end) if end else None,
                           generator_factory=factory, config=cfg, n_periods=periods,
                           n_trials=n_trials)
        s, w = res.summary, res.windows
        if w.empty:
            click.echo(f"{name}: no windows")
            continue
        rows.append((name, s["sharpe"], s["sharpe_ci_low"], s["sharpe_ci_high"], s["psr"],
                     s["deflated_sharpe"], float(w["max_drawdown"].max()),
                     s["mean_excess_return"], int(s["total_trades"])))

    click.echo(f"\nScoreboard — {len(syms)} symbols, {periods} OOS windows each, sizing={sizing}, "
               f"DSR trials={n_trials}")
    click.echo(f"{'strategy':16s} {'OOS Sharpe':>10s} {'95% CI':>16s} {'PSR':>5s} {'DSR':>5s} "
               f"{'worst DD':>8s} {'vs hold':>8s} {'trades':>6s}")
    for r in sorted(rows, key=lambda r: -r[5]):
        click.echo(f"{r[0]:16s} {r[1]:10.2f} [{r[2]:6.2f},{r[3]:6.2f}] {r[4]:5.2f} {r[5]:5.2f} "
                   f"{r[6]:8.1%} {r[7]:+8.1%} {r[8]:6d}")


if __name__ == "__main__":
    main()
