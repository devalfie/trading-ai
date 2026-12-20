#!/usr/bin/env python
"""
Multi-symbol walk-forward research run.

    python scripts/research.py --symbols AAPL,MSFT,SPY,QQQ,BTC-USD --start 2015-01-01
    python scripts/research.py --trend-filter --trials 4          # live engine
    python scripts/research.py --sizing vol_target ...            # legacy simulator

Prints a per-window table, pooled out-of-sample statistics (Sharpe with a
bootstrap confidence interval, Probabilistic and Deflated Sharpe) and a plain
verdict. Set TRADING_AI_DATA_PROVIDER=synthetic to try it offline (the
verdict is meaningless on synthetic data).

Be honest with --trials: count every configuration you have tried, or the
deflated Sharpe will flatter you.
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
from trading_ai.engine.signal_generator import GeneratorConfig, SignalGenerator  # noqa: E402


@click.command()
@click.option("--symbols", default="AAPL,MSFT,SPY,QQQ,GLD", show_default=True)
@click.option("--start", default="2015-01-01", show_default=True)
@click.option("--end", default=None)
@click.option("--periods", default=4, show_default=True, help="Walk-forward windows per symbol")
@click.option("--sizing", type=click.Choice(["risk", "vol_target"]), default="risk", show_default=True,
              help="risk = the live engine's sizing (live-engine replay); vol_target = legacy simulator only")
@click.option("--target-vol", default=0.15, show_default=True)
@click.option("--threshold", default=0.15, show_default=True, help="min composite score")
@click.option("--trend-filter/--no-trend-filter", default=False, show_default=True)
@click.option("--no-short", is_flag=True, help="Long-only")
@click.option("--trials", default=1, show_default=True, help="Configurations tried so far (for DSR)")
@click.option("--out", default="reports/research_windows.csv", show_default=True)
def main(symbols: str, start: str, end: str | None, periods: int, sizing: str, target_vol: float,
         threshold: float, trend_filter: bool, no_short: bool, trials: int, out: str) -> None:
    syms = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    cfg = BacktestConfig(engine="legacy" if sizing == "vol_target" else "live", sizing_mode=sizing, target_vol=target_vol, allow_short=not no_short)
    gen_cfg = GeneratorConfig(min_composite_score=threshold, trend_filter=trend_filter)

    result = run_research(
        syms,
        default_provider(cache_ttl_seconds=300, disk_cache=True),
        start=datetime.fromisoformat(start),
        end=datetime.fromisoformat(end) if end else None,
        generator_factory=lambda s: SignalGenerator(s, config=gen_cfg),
        config=cfg,
        n_periods=periods,
        n_trials=trials,
    )

    if result.windows.empty:
        click.echo("No results — check symbols/dates.")
        raise SystemExit(1)

    w = result.windows
    pd_fmt = w[["symbol", "window", "return", "hold_return", "excess_return",
                "sharpe", "max_drawdown", "trades"]].copy()
    for col in ("return", "hold_return", "excess_return", "max_drawdown"):
        pd_fmt[col] = pd_fmt[col].map(lambda v: f"{v:+.1%}" if v == v else "n/a")
    pd_fmt["sharpe"] = pd_fmt["sharpe"].map(lambda v: f"{v:.2f}")
    click.echo(pd_fmt.to_string(index=False))

    s = result.summary
    click.echo("\nPooled out-of-sample (equal weight across windows):")
    click.echo(f"  Sharpe            {s['sharpe']:.2f}   95% CI [{s['sharpe_ci_low']:.2f}, {s['sharpe_ci_high']:.2f}]")
    click.echo(f"  PSR (SR>0)        {s['psr']:.2f}")
    click.echo(f"  Deflated Sharpe   {s['deflated_sharpe']:.2f}   (trials={trials})")
    click.echo(f"  Windows profitable {s['pct_windows_profitable']:.0%}, beating hold {s['pct_windows_beating_hold']:.0%}")
    click.echo(f"\nVerdict: {result.verdict()}")

    Path(out).parent.mkdir(parents=True, exist_ok=True)
    w.to_csv(out, index=False)
    click.echo(f"Window table → {out}")


if __name__ == "__main__":
    main()
