"""
trading_ai.backtesting.metrics
================================
Comprehensive performance metrics calculator.

All standard quant finance metrics:
  Returns  : Total, CAGR, Annual, Monthly breakdown
  Risk     : Max drawdown, Avg drawdown, Volatility, VaR, CVaR
  Risk-Adj : Sharpe, Sortino, Calmar, Omega, Information Ratio
  Trades   : Win rate, Profit factor, Expectancy, Avg hold time
  Alpha/Beta to a benchmark

All calculations are vectorised (no row loops) for speed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import numpy as np
import pandas as pd
from loguru import logger

from trading_ai.core.models import PerformanceMetrics, Signal


# ══════════════════════════════════════════════════════════════
#  Performance Report container
# ══════════════════════════════════════════════════════════════

@dataclass
class PerformanceReport:
    """Full results of a backtest run."""
    symbol:       str
    config:       Any
    metrics:      PerformanceMetrics
    equity_curve: pd.Series               # DatetimeIndex → equity float
    trades:       pd.DataFrame            # one row per closed trade
    signals:      list[Signal]
    start_date:   Any
    end_date:     Any
    benchmark_curve:  pd.Series | None = None   # buy-and-hold equity, same capital
    benchmark_return: float | None     = None   # buy-and-hold total return
    exposure:         float | None     = None   # fraction of bars with a position

    @property
    def excess_return(self) -> float | None:
        """Strategy total return minus buy-and-hold. Positive = the AI added value."""
        if self.benchmark_return is None:
            return None
        return self.metrics.total_return - self.benchmark_return

    @property
    def duration_days(self) -> float:
        try:
            delta = pd.Timestamp(self.end_date) - pd.Timestamp(self.start_date)
            return delta.total_seconds() / 86400
        except Exception:
            return 0.0

    def print_summary(self) -> None:
        """Print a formatted summary to stdout."""
        print(f"\n{'═'*60}")
        print(f"  Backtest Report — {self.symbol}")
        print(f"  {self.start_date} → {self.end_date}")
        print(f"  Duration : {self.duration_days:.0f} days")
        print(f"{'═'*60}")
        print(f"  {self.metrics.summary()}")
        print(f"{'─'*60}")
        if not self.trades.empty:
            print(f"  Trades      : {self.metrics.total_trades}")
            print(f"  Win Rate    : {self.metrics.win_rate:.1%}")
            print(f"  Avg Win     : ${self.metrics.avg_win:,.2f}")
            print(f"  Avg Loss    : ${self.metrics.avg_loss:,.2f}")
            print(f"  Best Trade  : ${self.metrics.best_trade:,.2f}")
            print(f"  Worst Trade : ${self.metrics.worst_trade:,.2f}")
        print(f"{'═'*60}\n")


# ══════════════════════════════════════════════════════════════
#  Metrics Calculator
# ══════════════════════════════════════════════════════════════

class MetricsCalculator:
    """
    Computes all performance metrics from an equity curve and trade log.

    Parameters
    ----------
    risk_free_rate : Annual risk-free rate (default 4% = 0.04)
    periods_per_year : Trading periods in a year (252 daily, 52 weekly)
    """

    def __init__(
        self,
        risk_free_rate:   float = 0.04,
        periods_per_year: int   = 252,
    ) -> None:
        self.rfr = risk_free_rate
        self.ppy = periods_per_year

    def compute(
        self,
        equity_curve:    pd.Series,
        trades:          pd.DataFrame,
        initial_capital: float = 100_000.0,
    ) -> PerformanceMetrics:
        """
        Compute all metrics from equity curve and trade DataFrame.

        Parameters
        ----------
        equity_curve  : TimeSeries of portfolio equity values
        trades        : DataFrame with at minimum a 'pnl' column
        initial_capital : Starting capital
        """
        ec = equity_curve.dropna()
        if len(ec) < 2:
            logger.warning("Equity curve too short for metrics calculation")
            return self._empty_metrics()

        # ── Returns ──────────────────────────────────────────
        total_return  = float((ec.iloc[-1] / ec.iloc[0]) - 1)
        n_days        = max(1.0, self._duration_years(ec) * 365)
        n_years       = n_days / 365.0

        cagr          = float((ec.iloc[-1] / ec.iloc[0]) ** (1 / max(n_years, 0.01)) - 1)

        returns       = ec.pct_change().dropna()
        annual_return = float(returns.mean() * self.ppy)

        # ── Drawdown ─────────────────────────────────────────
        max_dd, avg_dd, dd_series = self._drawdown(ec)

        # ── Volatility ───────────────────────────────────────
        volatility = float(returns.std() * np.sqrt(self.ppy))

        # ── Risk-adjusted ────────────────────────────────────
        rfr_daily     = (1 + self.rfr) ** (1 / self.ppy) - 1
        excess_returns = returns - rfr_daily

        sharpe  = self._sharpe(returns)
        sortino = self._sortino(returns)
        calmar  = abs(cagr / max_dd) if max_dd != 0 else 0.0
        omega   = self._omega(returns)

        # ── Trade statistics ─────────────────────────────────
        if trades.empty or "pnl" not in trades.columns:
            t_stats = self._empty_trade_stats()
        else:
            t_stats = self._trade_statistics(trades)

        return PerformanceMetrics(
            total_return   = total_return,
            cagr           = cagr,
            annual_return  = annual_return,
            max_drawdown   = max_dd,
            avg_drawdown   = avg_dd,
            volatility     = volatility,
            sharpe_ratio   = sharpe,
            sortino_ratio  = sortino,
            calmar_ratio   = calmar,
            omega_ratio    = omega,
            **t_stats,
        )

    # ── Return metrics ───────────────────────────────────────

    def _duration_years(self, ec: pd.Series) -> float:
        try:
            idx = pd.DatetimeIndex(ec.index)
            return (idx[-1] - idx[0]).total_seconds() / (365.25 * 86400)
        except Exception:
            return max(1.0, len(ec) / self.ppy)

    # ── Drawdown ─────────────────────────────────────────────

    def _drawdown(self, ec: pd.Series) -> tuple[float, float, pd.Series]:
        """Return (max_dd, avg_dd, drawdown_series)."""
        peak   = ec.cummax()
        dd     = (ec - peak) / peak.replace(0, np.nan)
        max_dd = float(abs(dd.min()))
        avg_dd = float(abs(dd[dd < 0].mean())) if (dd < 0).any() else 0.0
        return max_dd, avg_dd, dd

    def drawdown_series(self, ec: pd.Series) -> pd.Series:
        """Public accessor — returns drawdown as fraction (negative values)."""
        _, _, dd = self._drawdown(ec)
        return dd

    # ── Risk-adjusted ────────────────────────────────────────

    def _sharpe(self, returns: pd.Series) -> float:
        rfr_per = self.rfr / self.ppy
        excess  = returns - rfr_per
        std     = float(returns.std())
        if std == 0:
            return 0.0
        return float(excess.mean() / std * np.sqrt(self.ppy))

    def _sortino(self, returns: pd.Series, mar: float = 0.0) -> float:
        """Sortino uses downside deviation (only negative returns)."""
        downside = returns[returns < mar]
        if len(downside) == 0:
            return float("inf")
        dd_std = float(np.sqrt((downside ** 2).mean()) * np.sqrt(self.ppy))
        if dd_std == 0:
            return 0.0
        excess_ann = float(returns.mean() * self.ppy) - mar
        return excess_ann / dd_std

    def _omega(self, returns: pd.Series, threshold: float = 0.0) -> float:
        """
        Omega Ratio = E[max(r-threshold, 0)] / E[max(threshold-r, 0)]

        > 1 : more probability mass above threshold than below
        """
        gains  = (returns - threshold).clip(lower=0).sum()
        losses = (threshold - returns).clip(lower=0).sum()
        return float(gains / losses) if losses > 0 else float("inf")

    def var(self, returns: pd.Series, confidence: float = 0.95) -> float:
        """Value at Risk at given confidence level (positive number)."""
        return float(abs(np.percentile(returns, (1 - confidence) * 100)))

    def cvar(self, returns: pd.Series, confidence: float = 0.95) -> float:
        """Conditional VaR (Expected Shortfall) — average of worst losses."""
        cutoff = np.percentile(returns, (1 - confidence) * 100)
        tail   = returns[returns <= cutoff]
        return float(abs(tail.mean())) if len(tail) > 0 else 0.0

    # ── Trade statistics ─────────────────────────────────────

    def _trade_statistics(self, trades: pd.DataFrame) -> dict[str, Any]:
        pnl    = trades["pnl"].values
        n      = len(pnl)
        wins   = pnl[pnl > 0]
        losses = pnl[pnl < 0]

        win_rate     = len(wins) / n if n > 0 else 0.0
        gross_profit = float(wins.sum()) if len(wins) > 0 else 0.0
        gross_loss   = float(abs(losses.sum())) if len(losses) > 0 else 0.0
        profit_factor = gross_profit / gross_loss if gross_loss > 0 else float("inf")
        avg_win       = float(wins.mean()) if len(wins) > 0 else 0.0
        avg_loss      = float(abs(losses.mean())) if len(losses) > 0 else 0.0

        # Holding time
        avg_holding_bars = 0.0
        if "entry_time" in trades.columns and "exit_time" in trades.columns:
            try:
                deltas = (pd.to_datetime(trades["exit_time"])
                          - pd.to_datetime(trades["entry_time"]))
                avg_holding_bars = float(deltas.dt.total_seconds().mean() / 3600)
            except Exception:
                pass

        expectancy = float(pnl.mean()) if n > 0 else 0.0

        return {
            "total_trades":    n,
            "win_rate":        win_rate,
            "profit_factor":   profit_factor,
            "avg_win":         avg_win,
            "avg_loss":        avg_loss,
            "expectancy":      expectancy,
            "avg_holding_bars": avg_holding_bars,
            "best_trade":      float(pnl.max()) if n > 0 else 0.0,
            "worst_trade":     float(pnl.min()) if n > 0 else 0.0,
            "avg_trade_pnl":   expectancy,
        }

    def _empty_trade_stats(self) -> dict[str, Any]:
        return {
            "total_trades": 0, "win_rate": 0.0, "profit_factor": 0.0,
            "avg_win": 0.0, "avg_loss": 0.0, "expectancy": 0.0,
            "avg_holding_bars": 0.0, "best_trade": 0.0, "worst_trade": 0.0,
            "avg_trade_pnl": 0.0,
        }

    def _empty_metrics(self) -> PerformanceMetrics:
        return PerformanceMetrics(
            total_return=0.0, cagr=0.0, annual_return=0.0,
            max_drawdown=0.0, avg_drawdown=0.0, volatility=0.0,
            sharpe_ratio=0.0, sortino_ratio=0.0, calmar_ratio=0.0, omega_ratio=0.0,
            **self._empty_trade_stats(),
        )

    # ── Monthly Returns ──────────────────────────────────────

    def monthly_returns(self, equity_curve: pd.Series) -> pd.DataFrame:
        """
        Return a pivot table of monthly returns (rows=year, cols=month).

        Values are percentage returns for each calendar month.
        """
        ec = equity_curve.dropna()
        if not isinstance(ec.index, pd.DatetimeIndex):
            try:
                ec.index = pd.DatetimeIndex(ec.index)
            except Exception:
                return pd.DataFrame()

        monthly = ec.resample("ME").last().pct_change().dropna()
        monthly.index = monthly.index.to_period("M")

        pivot = monthly.groupby([monthly.index.year, monthly.index.month]).first().unstack()
        pivot.columns = [
            "Jan","Feb","Mar","Apr","May","Jun",
            "Jul","Aug","Sep","Oct","Nov","Dec"
        ][:len(pivot.columns)]
        return pivot * 100   # as percentages

    def rolling_sharpe(self, equity_curve: pd.Series, window: int = 60) -> pd.Series:
        """Rolling Sharpe ratio over a moving window."""
        returns = equity_curve.pct_change().dropna()
        rfr_per = self.rfr / self.ppy
        excess  = returns - rfr_per
        roll_mean = excess.rolling(window).mean()
        roll_std  = returns.rolling(window).std()
        rs = roll_mean / roll_std.replace(0, np.nan) * np.sqrt(self.ppy)
        return rs.reindex(equity_curve.index).rename("rolling_sharpe")

    def alpha_beta(
        self,
        portfolio_returns: pd.Series,
        benchmark_returns: pd.Series,
    ) -> tuple[float, float]:
        """
        Compute Jensen's alpha and market beta vs a benchmark.

        Returns (alpha_annual, beta)
        """
        aligned = pd.concat([portfolio_returns, benchmark_returns], axis=1).dropna()
        if len(aligned) < 10:
            return 0.0, 1.0

        port = aligned.iloc[:, 0].values
        bench = aligned.iloc[:, 1].values

        beta  = float(np.cov(port, bench)[0, 1] / np.var(bench))
        alpha = float((np.mean(port) - beta * np.mean(bench)) * self.ppy)
        return alpha, beta

    # ── Streak analysis ──────────────────────────────────────

    def streak_analysis(self, trades: pd.DataFrame) -> dict[str, int]:
        """Return max winning and losing streaks."""
        if trades.empty or "pnl" not in trades.columns:
            return {"max_win_streak": 0, "max_loss_streak": 0}

        wins = (trades["pnl"] > 0).astype(int).values
        max_win = max_loss = cur_win = cur_loss = 0
        for w in wins:
            if w:
                cur_win  += 1; cur_loss = 0
                max_win   = max(max_win, cur_win)
            else:
                cur_loss += 1; cur_win  = 0
                max_loss  = max(max_loss, cur_loss)
        return {"max_win_streak": max_win, "max_loss_streak": max_loss}
