"""
trading_ai.backtesting.optimize
===============================
Walk-forward parameter selection that reports the *honest* result: how the
selection procedure itself performs on data it never saw.

For each fold (anchored, expanding window)::

    [ ---- train: try every candidate, pick best ---- | -- test: run winner -- ]

Only the test segments are scored. Tuning on all history and reporting the
best backtest is how strategies "work" in research and fail live; this
avoids that, and the deflated Sharpe is computed with ``n_trials = len(grid)``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import pandas as pd
from loguru import logger

from trading_ai.backtesting.backtester import BacktestConfig, Backtester
from trading_ai.backtesting.research import (
    bootstrap_sharpe_ci,
    deflated_sharpe_ratio,
    probabilistic_sharpe_ratio,
    sharpe_ratio,
)


@dataclass
class WalkForwardOptimization:
    folds: pd.DataFrame                     # one row per fold: chosen params, IS and OOS scores
    oos_returns: pd.Series                  # concatenated out-of-sample daily returns
    summary: dict[str, float] = field(default_factory=dict)

    @property
    def param_stability(self) -> float:
        """Share of folds that picked the most common parameter set (1.0 = very stable)."""
        if self.folds.empty:
            return 0.0
        return float(self.folds["params"].astype(str).value_counts(normalize=True).iloc[0])


def walk_forward_optimize(
    df: pd.DataFrame,
    symbol: str,
    make_generator: Callable[[Mapping[str, Any]], Any],
    grid: Sequence[Mapping[str, Any]],
    config: BacktestConfig | None = None,
    n_folds: int = 4,
    min_train_bars: int = 500,
    metric: str = "sharpe_ratio",
) -> WalkForwardOptimization:
    """
    Parameters
    ----------
    make_generator : params → object with ``generate(df_primary)`` (a SignalGenerator
                     or ``StrategySignalAdapter``); called fresh for every run
    grid           : candidate parameter sets (keep it small — every candidate
                     is a trial that the deflated Sharpe will charge you for)
    metric         : ``PerformanceMetrics`` attribute to maximise in-sample
    """
    cfg = config or BacktestConfig()
    if not grid:
        raise ValueError("grid must contain at least one parameter set")
    n = len(df)
    first_test = max(min_train_bars, cfg.warmup_bars + 50)
    if first_test >= n - n_folds * 20:
        raise ValueError(f"not enough bars ({n}) for {n_folds} folds after {first_test} training bars")
    edges = [first_test + (n - first_test) * k // n_folds for k in range(n_folds + 1)]

    rows: list[dict[str, Any]] = []
    oos_parts: list[pd.Series] = []
    for k in range(n_folds):
        start, end = edges[k], edges[k + 1]
        train = df.iloc[:start]
        scores = []
        for params in grid:
            try:
                rep = Backtester(make_generator(params), cfg).run(train, symbol)
                scores.append(float(getattr(rep.metrics, metric)))
            except Exception as exc:
                logger.debug(f"fold {k + 1} params {dict(params)} failed: {exc}")
                scores.append(float("-inf"))
        best_i = max(range(len(grid)), key=lambda i: scores[i])
        best = dict(grid[best_i])

        test_rep = Backtester(make_generator(best), cfg).run(df.iloc[:end], symbol, trade_start=start)
        r = test_rep.equity_curve.pct_change().dropna()
        oos_parts.append(r[~r.index.duplicated(keep="last")])
        rows.append({
            "fold": k + 1, "test_start": df.index[start], "test_end": df.index[end - 1],
            "params": best, "is_score": scores[best_i],
            "oos_return": test_rep.metrics.total_return,
            "oos_sharpe": test_rep.metrics.sharpe_ratio,
            "oos_max_drawdown": test_rep.metrics.max_drawdown,
            "oos_trades": test_rep.metrics.total_trades,
            "hold_return": test_rep.benchmark_return,
        })
        logger.info(f"WFO fold {k + 1}/{n_folds}: picked {best} (IS {scores[best_i]:.2f}) → "
                    f"OOS return {test_rep.metrics.total_return:+.2%}")

    folds = pd.DataFrame(rows)
    oos = pd.concat(oos_parts).sort_index() if oos_parts else pd.Series(dtype=float)
    oos = oos[~oos.index.duplicated(keep="last")]
    summary: dict[str, float] = {"n_folds": float(n_folds), "n_trials": float(len(grid))}
    if len(oos) > 2:
        lo, hi = bootstrap_sharpe_ci(oos, periods_per_year=cfg.periods_per_year)
        summary.update({
            "oos_sharpe": sharpe_ratio(oos, cfg.periods_per_year),
            "oos_sharpe_ci_low": lo, "oos_sharpe_ci_high": hi,
            "psr": probabilistic_sharpe_ratio(oos, 0.0, cfg.periods_per_year),
            "deflated_sharpe": deflated_sharpe_ratio(oos, len(grid), periods_per_year=cfg.periods_per_year),
            "oos_total_return": float((1 + oos).prod() - 1),
            "mean_is_score": float(folds["is_score"].replace(float("-inf"), float("nan")).mean()),
        })
    return WalkForwardOptimization(folds=folds, oos_returns=oos, summary=summary)
