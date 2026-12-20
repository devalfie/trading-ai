#!/usr/bin/env python
"""
Train → validate out-of-sample → register → (maybe) promote.

    python scripts/train_model.py --symbol SPY --start 2015-01-01
    python scripts/train_model.py --symbol SPY --labels triple_barrier --cv purged

1. Downloads history, trains XGBoost on the first ``--train-pct`` of it
   (purged CV by default, so CV accuracy is not inflated by overlapping labels).
2. Backtests the composite generator *with* the model on the unseen remainder,
   and the same generator *without* the model, both net of costs.
3. Registers the model with its out-of-sample metrics. It becomes the live
   champion only if its OOS Sharpe beats the current champion by the
   registry's margin AND it beats the no-ML baseline on the same window.

The live engine loads the champion via ``load_champion_ensemble(symbol)``.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

import click

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from trading_ai.backtesting.backtester import BacktestConfig, Backtester  # noqa: E402
from trading_ai.core.models import TimeFrame  # noqa: E402
from trading_ai.data import default_provider  # noqa: E402
from trading_ai.engine.signal_generator import GeneratorConfig, SignalGenerator  # noqa: E402
from trading_ai.models.ensemble import ModelEnsemble, WeightingStrategy  # noqa: E402
from trading_ai.models.registry import ModelRegistry  # noqa: E402
from trading_ai.models.xgboost_model import XGBoostModel  # noqa: E402


@click.command()
@click.option("--symbol", required=True)
@click.option("--start", default="2015-01-01", show_default=True)
@click.option("--train-pct", default=0.7, show_default=True)
@click.option("--labels", type=click.Choice(["fixed_pct", "atr_relative", "triple_barrier"]),
              default="atr_relative", show_default=True)
@click.option("--cv", type=click.Choice(["naive", "purged"]), default="purged", show_default=True)
@click.option("--sizing", type=click.Choice(["risk", "vol_target"]), default="risk", show_default=True,
              help="risk = the live engine's sizing (live-engine replay); vol_target = legacy simulator only")
@click.option("--registry", default="models/registry", show_default=True)
@click.option("--no-promote", is_flag=True, help="Register only")
def main(symbol: str, start: str, train_pct: float, labels: str, cv: str, sizing: str,
         registry: str, no_promote: bool) -> None:
    sym = symbol.upper()
    df = default_provider(cache_ttl_seconds=300, disk_cache=True).get_bars(
        sym, TimeFrame.D1, start=datetime.fromisoformat(start))
    split = int(len(df) * train_pct)
    if split < 400 or len(df) - split < 120:
        raise SystemExit(f"Not enough data: {len(df)} bars")

    model = XGBoostModel(name="xgb", lookback=split, labeling_scheme=labels, validation_scheme=cv)
    train_metrics = model.train(df.iloc[:split])
    click.echo(f"CV accuracy ({cv}): {train_metrics['cv_accuracy']:.3f}")

    ens = ModelEnsemble([model], strategy=WeightingStrategy.CONFIDENCE)
    ens._trained = True
    cfg = BacktestConfig(engine="legacy" if sizing == "vol_target" else "live", sizing_mode=sizing)
    gcfg = GeneratorConfig(min_composite_score=0.15)
    with_ml = Backtester(SignalGenerator(sym, ml_ensemble=ens, config=gcfg), cfg).run(df, sym, trade_start=split)
    no_ml = Backtester(SignalGenerator(sym, config=gcfg), cfg).run(df, sym, trade_start=split)

    m, b = with_ml.metrics, no_ml.metrics
    click.echo(f"OOS {df.index[split].date()} → {df.index[-1].date()}")
    click.echo(f"  with ML : return {m.total_return:+.2%}  sharpe {m.sharpe_ratio:.2f}  maxDD {m.max_drawdown:.1%}  trades {m.total_trades}")
    click.echo(f"  no ML   : return {b.total_return:+.2%}  sharpe {b.sharpe_ratio:.2f}  maxDD {b.max_drawdown:.1%}  trades {b.total_trades}")
    click.echo(f"  hold    : return {with_ml.benchmark_return:+.2%}")

    reg = ModelRegistry(registry)
    mv = reg.register(
        model, sym,
        metrics={"oos_sharpe": m.sharpe_ratio, "oos_return": m.total_return,
                 "oos_max_drawdown": m.max_drawdown, "baseline_oos_sharpe": b.sharpe_ratio,
                 "cv_accuracy": train_metrics["cv_accuracy"], "oos_trades": m.total_trades},
        data_info={"train_start": str(df.index[0]), "train_end": str(df.index[split - 1]),
                   "oos_end": str(df.index[-1]), "bars": len(df),
                   "registered_at": datetime.now(UTC).isoformat()},
        notes=f"labels={labels} cv={cv} sizing={sizing}",
    )
    click.echo(f"Registered {sym}/{mv.version}")

    if no_promote:
        return
    if m.sharpe_ratio <= b.sharpe_ratio:
        click.echo("Not promoted: the model does not beat the no-ML baseline out of sample.")
        return
    click.echo("Promoted to champion." if reg.promote(sym, mv.version)
               else "Not promoted: does not beat the current champion by enough.")


if __name__ == "__main__":
    main()
