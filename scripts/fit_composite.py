#!/usr/bin/env python
"""
Walk-forward fit of the composite signal's threshold and anti-churn cooldown.

    python scripts/fit_composite.py --symbols SPY,QQQ,AAPL --start 2012-01-01
    python scripts/fit_composite.py --thresholds 0.15,0.25,0.35 --cooldowns 0,10

For each symbol: anchored walk-forward; on every training window pick the
(threshold, cooldown) with the best Sharpe, then score it on the next unseen
window. Prints per-symbol OOS results, which settings were picked (stability),
and the baseline (current live setting) on the same windows for comparison.
"""

from __future__ import annotations

import itertools
import sys
from datetime import datetime
from pathlib import Path

import click

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from trading_ai.backtesting.backtester import BacktestConfig  # noqa: E402
from trading_ai.backtesting.optimize import walk_forward_optimize  # noqa: E402
from trading_ai.core.models import TimeFrame  # noqa: E402
from trading_ai.data import default_provider  # noqa: E402
from trading_ai.engine.signal_generator import GeneratorConfig, SignalGenerator  # noqa: E402

BASELINE = {"min_composite_score": 0.15, "flip_cooldown_bars": 0}


@click.command()
@click.option("--symbols", default="SPY,QQQ,AAPL", show_default=True)
@click.option("--start", default="2012-01-01", show_default=True)
@click.option("--end", default=None)
@click.option("--thresholds", default="0.15,0.25,0.35", show_default=True)
@click.option("--cooldowns", default="0,10", show_default=True)
@click.option("--folds", default=3, show_default=True)
@click.option("--sizing", type=click.Choice(["risk", "vol_target"]), default="risk", show_default=True,
              help="risk = the live engine's sizing (live-engine replay); vol_target = legacy simulator only")
def main(symbols: str, start: str, end: str | None, thresholds: str, cooldowns: str,
         folds: int, sizing: str) -> None:
    grid = [{"min_composite_score": float(t), "flip_cooldown_bars": int(c)}
            for t, c in itertools.product(thresholds.split(","), cooldowns.split(","))]
    cfg = BacktestConfig(engine="legacy" if sizing == "vol_target" else "live", sizing_mode=sizing)
    provider = default_provider(cache_ttl_seconds=3600, disk_cache=True)

    def make(sym: str):
        return lambda p: SignalGenerator(sym, config=GeneratorConfig(**p))

    for sym in [s.strip().upper() for s in symbols.split(",") if s.strip()]:
        df = provider.get_bars(sym, TimeFrame.D1, start=datetime.fromisoformat(start),
                               end=datetime.fromisoformat(end) if end else None)
        fitted = walk_forward_optimize(df, sym, make(sym), grid, cfg, n_folds=folds)
        base = walk_forward_optimize(df, sym, make(sym), [BASELINE], cfg, n_folds=folds)
        f, b = fitted.summary, base.summary
        click.echo(f"\n{sym}: fitted OOS Sharpe {f.get('oos_sharpe', 0):.2f} "
                   f"[{f.get('oos_sharpe_ci_low', 0):.2f}, {f.get('oos_sharpe_ci_high', 0):.2f}] "
                   f"return {f.get('oos_total_return', 0):+.1%} DSR {f.get('deflated_sharpe', 0):.2f} "
                   f"(trials {len(grid)}), stability {fitted.param_stability:.0%}")
        click.echo(f"{'':{len(sym)}}  baseline OOS Sharpe {b.get('oos_sharpe', 0):.2f} "
                   f"return {b.get('oos_total_return', 0):+.1%}")
        for _, row in fitted.folds.iterrows():
            click.echo(f"   fold {row['fold']}: {row['params']}  OOS {row['oos_return']:+.1%} "
                       f"trades {row['oos_trades']}")


if __name__ == "__main__":
    main()
