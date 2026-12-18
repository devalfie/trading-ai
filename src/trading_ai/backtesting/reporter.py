"""
trading_ai.backtesting.reporter
=================================
Generates detailed backtest reports in multiple formats.

Formats:
  - Console / Rich table (default)
  - HTML report with embedded Plotly charts
  - JSON export for programmatic consumption
  - CSV trade log
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd
from loguru import logger

from trading_ai.backtesting.metrics import MetricsCalculator, PerformanceReport


class BacktestReporter:
    """
    Generates and saves backtest reports.

    Usage
    -----
    reporter = BacktestReporter()
    reporter.print_console(report)
    reporter.save_html(report, "reports/backtest_AAPL.html")
    """

    def __init__(self, calculator: MetricsCalculator | None = None) -> None:
        self._calc = calculator or MetricsCalculator()

    # ── Console output ───────────────────────────────────────

    def print_console(self, report: PerformanceReport) -> None:
        """Print a detailed report to the console using Rich if available."""
        try:
            self._print_rich(report)
        except ImportError:
            self._print_plain(report)

    def _print_plain(self, report: PerformanceReport) -> None:
        m = report.metrics
        print(f"\n{'━'*65}")
        print(f"  BACKTEST REPORT — {report.symbol}")
        print(f"  Period : {report.start_date} → {report.end_date}")
        print(f"  Capital: ${report.config.initial_capital:,.0f}")
        print(f"{'━'*65}")
        print(f"  {'RETURNS':}")
        print(f"    Total Return   : {m.total_return:+.2%}")
        print(f"    CAGR           : {m.cagr:+.2%}")
        print(f"    Annual Return  : {m.annual_return:+.2%}")
        print(f"    Volatility     : {m.volatility:.2%}")
        print(f"  {'RISK':}")
        print(f"    Max Drawdown   : {m.max_drawdown:.2%}")
        print(f"    Avg Drawdown   : {m.avg_drawdown:.2%}")
        print(f"  {'RISK-ADJUSTED':}")
        print(f"    Sharpe Ratio   : {m.sharpe_ratio:.3f}")
        print(f"    Sortino Ratio  : {m.sortino_ratio:.3f}")
        print(f"    Calmar Ratio   : {m.calmar_ratio:.3f}")
        print(f"    Omega Ratio    : {m.omega_ratio:.3f}")
        print(f"  {'TRADES':}")
        print(f"    Total Trades   : {m.total_trades}")
        print(f"    Win Rate       : {m.win_rate:.1%}")
        print(f"    Profit Factor  : {m.profit_factor:.2f}")
        print(f"    Avg Win        : ${m.avg_win:,.2f}")
        print(f"    Avg Loss       : ${m.avg_loss:,.2f}")
        print(f"    Expectancy     : ${m.expectancy:,.2f}")
        print(f"    Best Trade     : ${m.best_trade:,.2f}")
        print(f"    Worst Trade    : ${m.worst_trade:,.2f}")
        print(f"    Avg Hold (hrs) : {m.avg_holding_bars:.1f}")
        print(f"{'━'*65}\n")

    def _print_rich(self, report: PerformanceReport) -> None:
        from rich.console import Console
        from rich.table import Table
        from rich import box

        console = Console()
        m = report.metrics

        table = Table(
            title=f"Backtest Report — {report.symbol}",
            box=box.ROUNDED,
            show_header=True,
            header_style="bold cyan",
        )
        table.add_column("Metric", style="bold", width=22)
        table.add_column("Value",  justify="right", width=16)

        def color(val: float, good_positive: bool = True) -> str:
            if good_positive:
                return f"[green]{val}" if val > 0 else f"[red]{val}"
            return f"[red]{val}" if val > 0 else f"[green]{val}"

        rows = [
            ("──── RETURNS ────", ""),
            ("Total Return",    f"{m.total_return:+.2%}"),
            ("CAGR",            f"{m.cagr:+.2%}"),
            ("Annual Return",   f"{m.annual_return:+.2%}"),
            ("Volatility",      f"{m.volatility:.2%}"),
            ("──── RISK ────",  ""),
            ("Max Drawdown",    f"{m.max_drawdown:.2%}"),
            ("Avg Drawdown",    f"{m.avg_drawdown:.2%}"),
            ("──── RISK-ADJ ─", ""),
            ("Sharpe Ratio",    f"{m.sharpe_ratio:.3f}"),
            ("Sortino Ratio",   f"{m.sortino_ratio:.3f}"),
            ("Calmar Ratio",    f"{m.calmar_ratio:.3f}"),
            ("Omega Ratio",     f"{m.omega_ratio:.3f}"),
            ("──── TRADES ───", ""),
            ("Total Trades",    str(m.total_trades)),
            ("Win Rate",        f"{m.win_rate:.1%}"),
            ("Profit Factor",   f"{m.profit_factor:.2f}"),
            ("Avg Win",         f"${m.avg_win:,.2f}"),
            ("Avg Loss",        f"${m.avg_loss:,.2f}"),
            ("Expectancy",      f"${m.expectancy:,.2f}"),
            ("Best Trade",      f"${m.best_trade:,.2f}"),
            ("Worst Trade",     f"${m.worst_trade:,.2f}"),
            ("Avg Hold (hrs)",  f"{m.avg_holding_bars:.1f}"),
        ]

        for label, value in rows:
            table.add_row(label, value)

        console.print(table)

    # ── HTML Report ──────────────────────────────────────────

    def save_html(
        self,
        report:     PerformanceReport,
        output_path: str | Path = "report.html",
    ) -> Path:
        """Generate a self-contained HTML report with Plotly charts."""
        try:
            import plotly.graph_objects as go
            from plotly.subplots import make_subplots
        except ImportError:
            logger.warning("plotly not available — saving CSV instead")
            return self.save_csv(report, str(output_path).replace(".html", ".csv"))

        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)

        fig = make_subplots(
            rows=3, cols=2,
            subplot_titles=[
                "Equity Curve", "Drawdown",
                "Trade PnL Distribution", "Monthly Returns",
                "Rolling Sharpe (60d)", "Win/Loss Breakdown",
            ],
            row_heights=[0.4, 0.3, 0.3],
            specs=[
                [{"colspan": 2}, None],
                [{"type": "xy"}, {"type": "xy"}],
                [{"type": "xy"}, {"type": "pie"}],
            ],
        )

        ec = report.equity_curve
        dd = self._calc.drawdown_series(ec)

        # Row 1: Equity curve
        fig.add_trace(go.Scatter(
            x=ec.index, y=ec.values,
            name="Equity", line=dict(color="#00d4ff", width=2),
            fill="tozeroy", fillcolor="rgba(0,212,255,0.05)",
        ), row=1, col=1)

        # Row 2a: Drawdown
        fig.add_trace(go.Scatter(
            x=dd.index, y=dd.values * 100,
            name="Drawdown %", line=dict(color="#ff4444", width=1.5),
            fill="tozeroy", fillcolor="rgba(255,68,68,0.1)",
        ), row=2, col=1)

        # Row 2b: PnL histogram
        if not report.trades.empty and "pnl" in report.trades.columns:
            pnl = report.trades["pnl"]
            fig.add_trace(go.Histogram(
                x=pnl, name="PnL",
                marker_color=["#00d4ff" if p > 0 else "#ff4444" for p in pnl],
                nbinsx=30,
            ), row=2, col=2)

        # Row 3a: Rolling Sharpe
        rolling_sr = self._calc.rolling_sharpe(ec, 60)
        fig.add_trace(go.Scatter(
            x=rolling_sr.index, y=rolling_sr.values,
            name="Rolling Sharpe", line=dict(color="#ffd700", width=1.5),
        ), row=3, col=1)
        fig.add_hline(y=0, line_dash="dash", line_color="gray", row=3, col=1)

        # Row 3b: Win/Loss pie
        m = report.metrics
        wins   = int(m.total_trades * m.win_rate)
        losses = m.total_trades - wins
        if m.total_trades > 0:
            fig.add_trace(go.Pie(
                labels=["Wins", "Losses"],
                values=[wins, losses],
                marker_colors=["#00d4ff", "#ff4444"],
                name="Win/Loss",
            ), row=3, col=2)

        fig.update_layout(
            title=f"Backtest Report — {report.symbol} "
                  f"({report.start_date} → {report.end_date})",
            template="plotly_dark",
            height=900,
            paper_bgcolor="#0a0e1a",
            plot_bgcolor="#0d1117",
            font=dict(color="#c9d1d9"),
            showlegend=False,
        )

        # ── Stats table ──────────────────────────────────────
        metrics_html = f"""
        <table style="color:#c9d1d9;border-collapse:collapse;width:100%;margin-top:20px">
          <tr style="background:#161b22">
            <th style="padding:8px;border:1px solid #30363d">Metric</th>
            <th style="padding:8px;border:1px solid #30363d">Value</th>
            <th style="padding:8px;border:1px solid #30363d">Metric</th>
            <th style="padding:8px;border:1px solid #30363d">Value</th>
          </tr>
          <tr>
            <td style="padding:8px;border:1px solid #30363d">Total Return</td>
            <td style="padding:8px;border:1px solid #30363d;color:{'#00d4ff' if m.total_return>0 else '#ff4444'}">{m.total_return:+.2%}</td>
            <td style="padding:8px;border:1px solid #30363d">Sharpe Ratio</td>
            <td style="padding:8px;border:1px solid #30363d">{m.sharpe_ratio:.3f}</td>
          </tr>
          <tr>
            <td style="padding:8px;border:1px solid #30363d">CAGR</td>
            <td style="padding:8px;border:1px solid #30363d;color:{'#00d4ff' if m.cagr>0 else '#ff4444'}">{m.cagr:+.2%}</td>
            <td style="padding:8px;border:1px solid #30363d">Sortino Ratio</td>
            <td style="padding:8px;border:1px solid #30363d">{m.sortino_ratio:.3f}</td>
          </tr>
          <tr>
            <td style="padding:8px;border:1px solid #30363d">Max Drawdown</td>
            <td style="padding:8px;border:1px solid #30363d;color:#ff4444">{m.max_drawdown:.2%}</td>
            <td style="padding:8px;border:1px solid #30363d">Win Rate</td>
            <td style="padding:8px;border:1px solid #30363d">{m.win_rate:.1%}</td>
          </tr>
          <tr>
            <td style="padding:8px;border:1px solid #30363d">Profit Factor</td>
            <td style="padding:8px;border:1px solid #30363d">{m.profit_factor:.2f}</td>
            <td style="padding:8px;border:1px solid #30363d">Total Trades</td>
            <td style="padding:8px;border:1px solid #30363d">{m.total_trades}</td>
          </tr>
        </table>
        """

        html = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="UTF-8">
  <title>Backtest — {report.symbol}</title>
  <style>
    body {{ background:#0a0e1a; color:#c9d1d9; font-family:'Segoe UI',sans-serif; padding:20px }}
    h1 {{ color:#00d4ff }}
  </style>
</head>
<body>
  <h1>🤖 Trading AI — Backtest Report</h1>
  {fig.to_html(full_html=False, include_plotlyjs='cdn')}
  {metrics_html}
  <p style="color:#666;margin-top:20px;font-size:12px">
    Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} |
    Commission: {report.config.commission_pct:.3%} |
    Slippage: {report.config.slippage_pct:.3%}
  </p>
</body>
</html>"""

        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(html, encoding="utf-8")
        logger.info(f"HTML report saved: {output_path}")
        return output_path

    # ── CSV / JSON ───────────────────────────────────────────

    def save_csv(
        self,
        report: PerformanceReport,
        output_path: str | Path = "trades.csv",
    ) -> Path:
        """Save trade log as CSV."""
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not report.trades.empty:
            report.trades.to_csv(path, index=False)
            logger.info(f"Trade log saved: {path}")
        return path

    def to_json(self, report: PerformanceReport) -> dict[str, Any]:
        """Serialize the report metrics and config as a JSON-serialisable dict."""
        m = report.metrics
        return {
            "symbol":     report.symbol,
            "start_date": str(report.start_date),
            "end_date":   str(report.end_date),
            "config": {
                "initial_capital": report.config.initial_capital,
                "commission_pct":  report.config.commission_pct,
                "slippage_pct":    report.config.slippage_pct,
            },
            "metrics": {
                "total_return":   m.total_return,
                "cagr":           m.cagr,
                "sharpe_ratio":   m.sharpe_ratio,
                "sortino_ratio":  m.sortino_ratio,
                "calmar_ratio":   m.calmar_ratio,
                "max_drawdown":   m.max_drawdown,
                "volatility":     m.volatility,
                "total_trades":   m.total_trades,
                "win_rate":       m.win_rate,
                "profit_factor":  m.profit_factor,
                "expectancy":     m.expectancy,
            },
        }
