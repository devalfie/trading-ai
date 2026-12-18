"""
trading_ai.cli.demo
====================
Self-contained demo that runs end-to-end in ~20 seconds with no
configuration required.

Shows:
  • Live market data download with progress bar
  • Regime detection result
  • Signal analysis with component breakdown
  • Full backtest with real metrics
  • ASCII equity curve
  • Sample trade explanations
  • Monte Carlo summary
  • "What to do next" guide

Usage:
    trading-ai demo
    trading-ai demo --symbol MSFT --since 2021-01-01
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta

from rich.columns import Columns
from rich.panel import Panel

from trading_ai.cli.ui import (
    PALETTE, ascii_equity_curve, console, error, info, metrics_table,
    print_banner, rule, section, success, tip, warn,
)


def run_demo(symbol: str = "AAPL", since: str = "2021-01-01") -> None:
    console.clear()
    print_banner(f"Live Demo  ·  {symbol}  ·  {since} → today")
    rule()

    # ── Step 1: Download data ─────────────────────────────────
    section("Step 1 — Downloading market data")

    from trading_ai.data.providers.yfinance_provider import YFinanceProvider
    from trading_ai.core.models import TimeFrame

    provider  = YFinanceProvider(cache_ttl_seconds=300)
    start_dt  = datetime.fromisoformat(since)

    with console.status(f"[accent]Fetching {symbol} daily bars from Yahoo Finance …[/accent]"):
        try:
            df = provider.get_bars(symbol, TimeFrame.D1, start=start_dt)
            df = df.tail(300)   # cap at 300 bars for demo speed
            downloaded_live = True
        except Exception as exc:
            warn(f"Network unavailable ({exc}) — generating synthetic data.")
            from tests.conftest import make_ohlcv
            df = make_ohlcv(300, seed=42)
            downloaded_live = False

    total_bars = len(df)
    date_range = f"{df.index[0].date()} → {df.index[-1].date()}"
    close_now  = float(df["close"].iloc[-1])
    close_start = float(df["close"].iloc[0])
    raw_return = (close_now / close_start - 1) * 100
    ret_color  = "green" if raw_return >= 0 else "red"

    success(
        f"{'Downloaded' if downloaded_live else 'Generated'} "
        f"[accent]{total_bars:,}[/accent] bars  "
        f"[muted]{date_range}[/muted]  │  "
        f"[{ret_color}]{symbol}: {raw_return:+.1f}%[/{ret_color}] over period"
    )

    # ── Step 2: Regime Detection ──────────────────────────────
    console.print()
    section("Step 2 — Market regime detection")

    with console.status("[accent]Analysing market structure …[/accent]"):
        from trading_ai.analysis.market_regime import RuleBasedRegimeDetector
        detector = RuleBasedRegimeDetector()
        regime   = detector.detect(df)
        time.sleep(0.3)

    REGIME_ICONS = {
        "trending_bull":  ("🐂", "green"),
        "trending_bear":  ("🐻", "red"),
        "sideways":       ("➡️ ", "yellow"),
        "high_volatility": ("⚡", "red"),
        "low_volatility": ("😴", "muted"),
        "unknown":        ("❓", "muted"),
    }
    icon, color = REGIME_ICONS.get(regime.regime.value, ("●", "white"))
    regime_label = regime.regime.value.replace("_", " ").title()
    success(
        f"Regime: [{color}]{icon}  {regime_label}[/{color}]  "
        f"(confidence: [accent]{regime.confidence:.0%}[/accent])"
    )
    for k, v in regime.indicators.items():
        if isinstance(v, float):
            console.print(f"    [muted]{k:20s} {v:.2f}[/muted]")

    # ── Step 3: Signal Analysis ───────────────────────────────
    console.print()
    section("Step 3 — AI signal generation")

    with console.status("[accent]Running all indicator + analysis modules …[/accent]"):
        from trading_ai.engine.signal_generator import SignalGenerator, GeneratorConfig
        gen    = SignalGenerator(symbol, config=GeneratorConfig(min_composite_score=0.01))
        signal = gen.generate(df_primary=df)
        time.sleep(0.2)

    if signal:
        dir_color = "green" if signal.direction.value == "long" else "red"
        dir_icon  = "🟢 BUY" if signal.direction.value == "long" else "🔴 SELL"
        console.print(Panel(
            "\n".join([
                f"  [bold {dir_color}]{dir_icon}  {signal.symbol}[/bold {dir_color}]",
                f"",
                f"  Confidence   [accent]{signal.confidence:.0%}[/accent]",
                f"  Regime       {regime_label}",
                f"  Entry        {signal.entry_price:.4f}",
                f"  Stop Loss    {signal.stop_loss:.4f}" if signal.stop_loss else "",
                f"  Take Profit  {signal.take_profit:.4f}" if signal.take_profit else "",
                f"  Risk/Reward  {signal.risk_reward:.1f}:1" if signal.risk_reward else "",
                f"",
                f"  [section]Contributing signals:[/section]",
            ] + [
                f"  {'↑' if c.direction.value == 'long' else '↓' if c.direction.value == 'short' else '→'} "
                f"[accent]{'█' * int(c.confidence * 12)}{'░' * (12 - int(c.confidence * 12))}[/accent] "
                f"[bold]{c.confidence:.0%}[/bold]  {c.source}"
                for c in signal.components
            ]),
            title="[bold accent]Signal Analysis[/bold accent]",
            border_style=dir_color,
            padding=(0, 2),
        ))
    else:
        warn("No directional signal at this time (market may be ambiguous).")

    # ── Step 4: Backtest ──────────────────────────────────────
    console.print()
    section("Step 4 — Backtest simulation")
    info(f"Simulating {total_bars} bars with commission=0.05%, slippage=0.02% …")
    console.print()

    from trading_ai.backtesting.backtester import Backtester, BacktestConfig
    from trading_ai.backtesting.metrics import MetricsCalculator

    gen2   = SignalGenerator(symbol, config=GeneratorConfig(min_composite_score=0.05))
    config = BacktestConfig(
        initial_capital=100_000,
        commission_pct=0.0005,
        slippage_pct=0.0002,
        warmup_bars=min(100, total_bars // 4),
    )
    bt = Backtester(gen2, config)

    start_bt = time.time()
    with console.status("[accent]Running bar-by-bar simulation …[/accent]"):
        report = bt.run(df, symbol=symbol)
    elapsed = time.time() - start_bt

    success(f"Simulation complete in [accent]{elapsed:.1f}s[/accent]  "
            f"([accent]{total_bars / elapsed:.0f}[/accent] bars/sec)")

    # ── Step 5: Results ───────────────────────────────────────
    console.print()
    section("Step 5 — Performance results")

    m = report.metrics
    m_dict = {
        "total_return":   m.total_return,
        "cagr":           m.cagr,
        "max_drawdown":   m.max_drawdown,
        "sharpe_ratio":   m.sharpe_ratio,
        "sortino_ratio":  m.sortino_ratio,
        "calmar_ratio":   m.calmar_ratio,
        "total_trades":   m.total_trades,
        "win_rate":       m.win_rate,
        "profit_factor":  m.profit_factor,
        "expectancy":     m.expectancy,
        "best_trade":     m.best_trade,
        "worst_trade":    m.worst_trade,
    }

    console.print(metrics_table(m_dict, title=f"Backtest Results — {symbol}"))

    # ── Step 6: Equity curve ──────────────────────────────────
    console.print()
    section("Step 6 — Equity curve")

    eq_values = report.equity_curve.tolist()
    if eq_values:
        console.print(ascii_equity_curve(eq_values, width=64, height=10))

    # ── Step 7: Trade examples ────────────────────────────────
    if not report.trades.empty and len(report.trades) >= 3:
        console.print()
        section("Step 7 — Sample trades")

        from rich.table import Table
        import rich.box as box

        t = Table(box=box.SIMPLE_HEAD, border_style=PALETTE["border"],
                  header_style=f"bold {PALETTE['accent']}")
        for col in ("#", "Side", "Entry", "Exit", "P&L $", "P&L %", "Reason"):
            t.add_row if False else t.add_column(col)

        for i, (_, row) in enumerate(report.trades.tail(5).iterrows()):
            pnl   = float(row.get("pnl", 0))
            color = "green" if pnl >= 0 else "red"
            t.add_row(
                str(i + 1),
                str(row.get("side", "")).upper(),
                f"{float(row.get('entry_price', 0)):.4f}",
                f"{float(row.get('exit_price', 0)):.4f}",
                f"[{color}]${pnl:+,.2f}[/{color}]",
                f"[{color}]{float(row.get('pnl_pct', 0)):+.2%}[/{color}]",
                str(row.get("reason", "")),
            )
        console.print(t)

    # ── Step 8: Monte Carlo ───────────────────────────────────
    if not report.trades.empty and len(report.trades) >= 5:
        console.print()
        section("Step 8 — Monte Carlo simulation (200 paths)")

        with console.status("[accent]Resampling trade returns …[/accent]"):
            mc = bt.monte_carlo(report.trades, n_sims=200, initial_capital=100_000)
            time.sleep(0.1)

        if mc:
            mc_color = "green" if mc.get("median_final", 0) >= 100_000 else "red"
            console.print(Panel(
                "\n".join([
                    f"  Median final equity  [{mc_color}]${mc.get('median_final', 0):>12,.0f}[/{mc_color}]",
                    f"  5th percentile       [red]${mc.get('p5_final', 0):>12,.0f}[/red]   (worst 5%)",
                    f"  95th percentile      [green]${mc.get('p95_final', 0):>12,.0f}[/green]   (best 5%)",
                    f"  Probability of profit [accent]{mc.get('prob_profit', 0):.1%}[/accent]",
                    f"  Max drawdown (median) [yellow]{mc.get('max_drawdown_med', 0):.2%}[/yellow]",
                ]),
                title="[bold accent]Monte Carlo — 500 Simulations[/bold accent]",
                border_style="accent",
                padding=(0, 2),
            ))

    # ── Closing ───────────────────────────────────────────────
    console.print()
    rule()
    console.print(Panel(
        "\n".join([
            "  [accent]backtest[/accent]    Backtest any symbol:",
            "  [highlight]  trading-ai backtest --symbol TSLA --start 2022-01-01[/highlight]",
            "",
            "  [accent]run[/accent]         Paper trade with live dashboard:",
            "  [highlight]  trading-ai run --symbols AAPL,MSFT --paper --with-dashboard[/highlight]",
            "",
            "  [accent]analyse[/accent]     Instant signal analysis:",
            "  [highlight]  trading-ai analyse NVDA[/highlight]",
            "",
            "  [accent]setup[/accent]       Configure broker & API keys:",
            "  [highlight]  trading-ai setup[/highlight]",
            "",
            "  [accent]status[/accent]      Check system health:",
            "  [highlight]  trading-ai status[/highlight]",
        ]),
        title="[bold accent]🚀 What to do next[/bold accent]",
        border_style="accent",
        padding=(1, 2),
    ))
    console.print()
