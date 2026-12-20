"""
trading_ai.backtesting.research
===============================
Honest strategy evaluation across many symbols and out-of-sample windows.

A single backtest on a single symbol says almost nothing about whether a
strategy will make money: with enough tweaking any curve can be made to look
good. This module answers the question that matters — *is there evidence of
an edge after costs, out of sample, across instruments?* — with:

* walk-forward runs per symbol (ML retrained on past data only)
* buy-and-hold comparison per window
* Probabilistic Sharpe Ratio (PSR): probability the true Sharpe > 0 given
  the sample length, skew and fat tails
* Deflated Sharpe Ratio (DSR): PSR corrected for how many configurations
  you tried (selection bias / backtest overfitting)
* block-bootstrap confidence interval for the Sharpe ratio

References: Bailey & López de Prado, "The Sharpe Ratio Efficient Frontier"
(2012) and "The Deflated Sharpe Ratio" (2014).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import numpy as np
import pandas as pd
from loguru import logger
from scipy import stats

from trading_ai.backtesting.backtester import BacktestConfig, Backtester
from trading_ai.backtesting.metrics import PerformanceReport
from trading_ai.core.models import TimeFrame

_EULER_GAMMA = 0.5772156649015329


# ══════════════════════════════════════════════════════════════
#  Sharpe-ratio statistics
# ══════════════════════════════════════════════════════════════

def sharpe_ratio(returns: pd.Series | np.ndarray, periods_per_year: int = 252) -> float:
    """Annualised Sharpe of per-period returns (risk-free = 0)."""
    r = np.asarray(returns, dtype=float)
    r = r[np.isfinite(r)]
    if len(r) < 2 or r.std(ddof=1) == 0:
        return 0.0
    return float(r.mean() / r.std(ddof=1) * math.sqrt(periods_per_year))


def probabilistic_sharpe_ratio(
    returns: pd.Series | np.ndarray,
    benchmark_sr: float = 0.0,
    periods_per_year: int = 252,
) -> float:
    """
    P(true Sharpe > benchmark_sr) given the observed returns.

    Works on per-period Sharpe internally; ``benchmark_sr`` is annualised.
    Accounts for sample length, skewness and kurtosis (fat tails make a
    given Sharpe less trustworthy).
    """
    r = np.asarray(returns, dtype=float)
    r = r[np.isfinite(r)]
    n = len(r)
    if n < 3 or r.std(ddof=1) == 0:
        return 0.5 if n >= 3 else 0.0
    sr = r.mean() / r.std(ddof=1)
    sr_b = benchmark_sr / math.sqrt(periods_per_year)
    skew = float(stats.skew(r))
    kurt = float(stats.kurtosis(r, fisher=False))
    denom = math.sqrt(max(1e-12, 1 - skew * sr + (kurt - 1) / 4 * sr**2))
    return float(stats.norm.cdf((sr - sr_b) * math.sqrt(n - 1) / denom))


def expected_max_sharpe(n_trials: int, sr_std: float) -> float:
    """
    Expected maximum Sharpe (per period) among ``n_trials`` strategies with
    zero true Sharpe and cross-trial Sharpe std ``sr_std`` — the bar a
    "best of N" result must clear to be meaningful.
    """
    if n_trials <= 1:
        return 0.0
    z1 = stats.norm.ppf(1 - 1 / n_trials)
    z2 = stats.norm.ppf(1 - 1 / (n_trials * math.e))
    return float(sr_std * ((1 - _EULER_GAMMA) * z1 + _EULER_GAMMA * z2))


def deflated_sharpe_ratio(
    returns: pd.Series | np.ndarray,
    n_trials: int,
    trial_sharpes_std: float | None = None,
    periods_per_year: int = 252,
) -> float:
    """
    PSR against the Sharpe you would expect from the best of ``n_trials``
    worthless strategies. Values above ~0.95 suggest a real edge.

    ``trial_sharpes_std`` is the std of the *annualised* Sharpe ratios across
    all configurations you tried. If unknown, 0.5 is a conservative guess.
    """
    std_ann = 0.5 if trial_sharpes_std is None else trial_sharpes_std
    sr0_per = expected_max_sharpe(n_trials, std_ann / math.sqrt(periods_per_year))
    return probabilistic_sharpe_ratio(
        returns, benchmark_sr=sr0_per * math.sqrt(periods_per_year),
        periods_per_year=periods_per_year,
    )


def bootstrap_sharpe_ci(
    returns: pd.Series | np.ndarray,
    n_boot: int = 1000,
    block: int = 20,
    alpha: float = 0.05,
    periods_per_year: int = 252,
    seed: int = 7,
) -> tuple[float, float]:
    """
    Moving-block bootstrap CI for the annualised Sharpe. Blocks keep the
    volatility clustering that an i.i.d. bootstrap would destroy.
    """
    r = np.asarray(returns, dtype=float)
    r = r[np.isfinite(r)]
    n = len(r)
    if n < block * 2:
        return (float("nan"), float("nan"))
    rng = np.random.default_rng(seed)
    n_blocks = math.ceil(n / block)
    starts = rng.integers(0, n - block + 1, size=(n_boot, n_blocks))
    offsets = np.arange(block)
    samples = r[(starts[:, :, None] + offsets).reshape(n_boot, -1)[:, :n]]
    sd = samples.std(axis=1, ddof=1)
    srs = np.where(sd > 0, samples.mean(axis=1) / np.where(sd > 0, sd, 1), 0.0)
    srs *= math.sqrt(periods_per_year)
    return (float(np.quantile(srs, alpha / 2)), float(np.quantile(srs, 1 - alpha / 2)))


# ══════════════════════════════════════════════════════════════
#  Multi-symbol walk-forward study
# ══════════════════════════════════════════════════════════════

@dataclass
class ResearchResult:
    """Outcome of a multi-symbol walk-forward study."""
    windows: pd.DataFrame                    # one row per (symbol, window)
    oos_returns: pd.Series                   # equal-weight daily returns, all OOS windows
    summary: dict[str, float] = field(default_factory=dict)
    reports: dict[str, list[PerformanceReport]] = field(default_factory=dict)

    def verdict(self) -> str:
        s = self.summary
        if not s or s.get("n_windows", 0) == 0:
            return "No out-of-sample windows were produced — not enough data."
        dsr = s.get("deflated_sharpe", 0.0)
        beat = s.get("pct_windows_beating_hold", 0.0)
        if dsr >= 0.95 and s.get("sharpe", 0) > 0:
            return (f"Evidence of an edge: deflated Sharpe {dsr:.2f} (≥0.95), "
                    f"beat buy-and-hold in {beat:.0%} of windows.")
        if s.get("psr", 0) >= 0.9:
            return (f"Promising but not proven: PSR {s['psr']:.2f}, deflated Sharpe "
                    f"{dsr:.2f}. Could be luck from trying many settings.")
        return (f"No reliable edge yet: PSR {s.get('psr', 0):.2f}, deflated Sharpe {dsr:.2f}. "
                f"Do not trade this with real money.")


def run_research(
    symbols: Sequence[str],
    provider: Any,
    start: datetime,
    end: datetime | None = None,
    generator_factory: Callable[[str], Any] | None = None,
    config: BacktestConfig | None = None,
    n_periods: int = 4,
    train_pct: float = 0.5,
    n_trials: int = 1,
    timeframe: TimeFrame = TimeFrame.D1,
) -> ResearchResult:
    """
    Walk-forward every symbol and pool the out-of-sample results.

    Parameters
    ----------
    symbols           : instruments to test (more = more trustworthy)
    provider          : any ``DataProvider`` (``get_bars``)
    generator_factory : ``symbol -> SignalGenerator``; default composite generator
    config            : backtest settings shared by every run
    n_periods         : walk-forward windows per symbol
    train_pct         : share of each window used for (re)training
    n_trials          : how many strategy configurations you have tried in
                        total — feeds the deflated Sharpe ratio. Be honest.
    """
    from trading_ai.engine.signal_generator import GeneratorConfig, SignalGenerator

    cfg = config or BacktestConfig()
    factory = generator_factory or (
        lambda s: SignalGenerator(s, config=GeneratorConfig(min_composite_score=0.15))
    )

    rows: list[dict[str, Any]] = []
    daily: dict[str, pd.Series] = {}
    reports: dict[str, list[PerformanceReport]] = {}

    for sym in symbols:
        try:
            df = provider.get_bars(sym, timeframe, start=start, end=end)
        except Exception as exc:
            logger.warning(f"research: {sym} data failed: {exc}")
            continue
        if len(df) < cfg.warmup_bars + 100:
            logger.warning(f"research: {sym} has only {len(df)} bars — skipped")
            continue

        bt = Backtester(factory(sym), cfg)
        try:
            wf = bt.walk_forward(df, train_pct=train_pct, n_periods=n_periods, symbol=sym)
        except Exception as exc:
            logger.warning(f"research: {sym} walk-forward failed: {exc}")
            continue
        reports[sym] = wf

        for k, rep in enumerate(wf):
            m = rep.metrics
            rows.append({
                "symbol": sym, "window": k + 1,
                "start": rep.start_date, "end": rep.end_date,
                "return": m.total_return, "sharpe": m.sharpe_ratio,
                "max_drawdown": m.max_drawdown, "trades": m.total_trades,
                "win_rate": m.win_rate, "hold_return": rep.benchmark_return,
                "excess_return": rep.excess_return, "exposure": rep.exposure,
            })
            r = rep.equity_curve.pct_change().dropna()
            daily[f"{sym}#{k}"] = r[~r.index.duplicated(keep="last")]

    windows = pd.DataFrame(rows)
    if daily:
        # Equal-weight portfolio of all OOS windows (missing days = flat)
        oos = pd.concat(daily, axis=1).fillna(0.0).mean(axis=1).sort_index()
    else:
        oos = pd.Series(dtype=float)

    summary: dict[str, float] = {"n_symbols": float(len(reports)), "n_windows": float(len(windows))}
    if not windows.empty and len(oos) > 2:
        lo, hi = bootstrap_sharpe_ci(oos, periods_per_year=cfg.periods_per_year)
        trial_std = float(windows["sharpe"].std()) if len(windows) > 1 else None
        summary.update({
            "sharpe": sharpe_ratio(oos, cfg.periods_per_year),
            "sharpe_ci_low": lo, "sharpe_ci_high": hi,
            "psr": probabilistic_sharpe_ratio(oos, 0.0, cfg.periods_per_year),
            "deflated_sharpe": deflated_sharpe_ratio(
                oos, max(n_trials, 1),
                trial_sharpes_std=trial_std if n_trials > 1 else None,
                periods_per_year=cfg.periods_per_year),
            "mean_window_return": float(windows["return"].mean()),
            "mean_excess_return": float(windows["excess_return"].mean()),
            "pct_windows_profitable": float((windows["return"] > 0).mean()),
            "pct_windows_beating_hold": float((windows["excess_return"] > 0).mean()),
            "total_trades": float(windows["trades"].sum()),
        })
    return ResearchResult(windows=windows, oos_returns=oos, summary=summary, reports=reports)
