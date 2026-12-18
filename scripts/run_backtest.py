#!/usr/bin/env python3
"""
scripts/run_backtest.py
========================
Standalone backtest script — alternative to the CLI command.

Usage:
    python scripts/run_backtest.py --symbol AAPL --start 2022-01-01
    python scripts/run_backtest.py --symbols AAPL MSFT NVDA --start 2021-01-01
"""

from __future__ import annotations

import sys
import argparse
from datetime import datetime
from pathlib import Path

# Make sure the package is importable from the repo root
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from trading_ai.backtesting.backtester import Backtester, BacktestConfig
from trading_ai.backtesting.reporter import BacktestReporter
from trading_ai.core.models import TimeFrame
from trading_ai.data.providers.yfinance_provider import YFinanceProvider
from trading_ai.engine.signal_generator import SignalGenerator, GeneratorConfig
from loguru import logger


def run_single(
    symbol:    str,
    start:     str,
    end:       str | None = None,
    capital:   float      = 100_000.0,
    output:    str        = "reports",
    train_ml:  bool       = False,
) -> None:
    provider = YFinanceProvider(cache_ttl_seconds=300)
    start_dt = datetime.fromisoformat(start)
    end_dt   = datetime.fromisoformat(end) if end else datetime.utcnow()

    logger.info(f"Downloading data: {symbol} {start} → {end or 'now'}")
    df = provider.get_bars(symbol, TimeFrame.D1, start=start_dt, end=end_dt)

    if len(df) < 250:
        logger.error(f"Not enough data ({len(df)} bars). Need ≥250.")
        return

    logger.info(f"Got {len(df)} bars")

    # Optional ML training
    ensemble = None
    if train_ml:
        from trading_ai.models.xgboost_model import XGBoostModel
        from trading_ai.models.ensemble import ModelEnsemble, WeightingStrategy
        logger.info("Training XGBoost ensemble …")
        xgb = XGBoostModel(name="xgb", lookback=min(800, len(df) - 50))
        ensemble = ModelEnsemble([xgb], strategy=WeightingStrategy.CONFIDENCE)
        try:
            ensemble.train(df.head(int(len(df) * 0.7)))
        except Exception as exc:
            logger.warning(f"ML training failed: {exc}")
            ensemble = None

    generator = SignalGenerator(
        symbol=symbol,
        ml_ensemble=ensemble,
        config=GeneratorConfig(min_composite_score=0.15),
    )

    config    = BacktestConfig(initial_capital=capital, warmup_bars=200)
    backtester = Backtester(generator, config)
    reporter   = BacktestReporter()

    logger.info("Running backtest …")
    report = backtester.run(df, symbol=symbol)
    reporter.print_console(report)

    Path(output).mkdir(parents=True, exist_ok=True)
    html_path = Path(output) / f"{symbol}_{start}.html"
    reporter.save_html(report, html_path)
    logger.info(f"Report saved: {html_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Trading AI Backtest Runner")
    parser.add_argument("--symbol",   default="AAPL")
    parser.add_argument("--start",    default="2022-01-01")
    parser.add_argument("--end",      default=None)
    parser.add_argument("--capital",  type=float, default=100_000.0)
    parser.add_argument("--output",   default="reports")
    parser.add_argument("--train-ml", action="store_true")
    args = parser.parse_args()

    run_single(
        symbol   = args.symbol.upper(),
        start    = args.start,
        end      = args.end,
        capital  = args.capital,
        output   = args.output,
        train_ml = args.train_ml,
    )


if __name__ == "__main__":
    main()
