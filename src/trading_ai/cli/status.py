"""
trading_ai.cli.status
======================
System health check — shows what's installed, configured, and working.

Usage:
    trading-ai status
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

from rich import box
from rich.columns import Columns
from rich.panel import Panel
from rich.table import Table

from trading_ai.cli.ui import (
    PALETTE,
    console,
    info,
    print_banner,
    rule,
    section,
    success,
    tip,
    warn,
)


def _check(mod: str) -> bool:
    try:
        __import__(mod)
        return True
    except ImportError:
        return False


def run_status(env_path: Path) -> None:
    print_banner("System Status")
    rule()

    # ── 1. Core packages ─────────────────────────────────────
    section("Core Packages")
    core = [
        ("pandas",    "Data"),
        ("numpy",     "Numerics"),
        ("yfinance",  "Market data"),
        ("xgboost",   "ML — XGBoost"),
        ("sklearn",   "ML — Scikit-learn"),
        ("scipy",     "Statistics"),
        ("plotly",    "Charts"),
        ("dash",      "Dashboard"),
        ("loguru",    "Logging"),
    ]
    optional = [
        ("torch",                "Deep learning"),
        ("stable_baselines3",    "RL — PPO"),
        ("lightgbm",             "ML — LightGBM"),
        ("alpaca_trade_api",     "Alpaca broker"),
        ("vaderSentiment",       "Sentiment (VADER)"),
        ("shap",                 "SHAP explainability"),
        ("optuna",               "Hyperparameter tuning"),
    ]

    t_core = Table(box=box.SIMPLE_HEAD, border_style=PALETTE["border"],
                   header_style=f"bold {PALETTE['accent']}", show_header=True)
    t_core.add_column("Package", min_width=22)
    t_core.add_column("Purpose", min_width=18)
    t_core.add_column("Status", justify="center", min_width=12)

    all_core_ok = True
    for mod, purpose in core:
        ok    = _check(mod)
        all_core_ok = all_core_ok and ok
        icon  = "[green]✓ installed[/green]" if ok else "[red]✗ missing[/red]"
        t_core.add_row(mod, purpose, icon)

    t_opt = Table(box=box.SIMPLE_HEAD, border_style=PALETTE["border"],
                  header_style=f"bold {PALETTE['accent']}", show_header=True)
    t_opt.add_column("Package", min_width=22)
    t_opt.add_column("Feature", min_width=22)
    t_opt.add_column("Status", justify="center", min_width=12)

    for mod, purpose in optional:
        ok   = _check(mod)
        icon = "[green]✓[/green]" if ok else "[muted]○ optional[/muted]"
        t_opt.add_row(mod, purpose, icon)

    console.print(Columns([t_core, t_opt], equal=False, expand=False))

    if not all_core_ok:
        warn("Some core packages are missing.")
        tip("pip install -e '.' --break-system-packages")
    else:
        success("All core packages installed")

    # ── 2. Configuration ─────────────────────────────────────
    console.print()
    section("Configuration")

    env_file = Path(env_path)

    env_data: dict[str, str] = {}
    if env_file.exists():
        success(f".env found: [highlight]{env_file}[/highlight]")
        # Parse it
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            env_data[key.strip()] = value.strip()

        checks = [
            ("ALPACA_API_KEY",       "Alpaca API key",      False),
            ("ALPACA_SECRET_KEY",    "Alpaca secret key",   False),
            ("ALPACA_BASE_URL",      "Alpaca base URL",     True),
            ("NEWS_API_KEY",         "News sentiment API",  False),
            ("INITIAL_CAPITAL",      "Initial capital",     True),
            ("MAX_DAILY_LOSS_PCT",   "Daily loss limit",    True),
        ]
        for var, label, show_val in checks:
            val = env_data.get(var) or os.environ.get(var, "")
            if val:
                display = val if show_val else f"{val[:4]}****"
                success(f"{label}: [accent]{display}[/accent]")
            else:
                warn(f"{label}: [muted]not set[/muted]")
    else:
        warn(f".env not found at [highlight]{env_file}[/highlight]")
        tip("Run [highlight]trading-ai setup[/highlight] to create it")

    # ── 3. Data provider test ─────────────────────────────────
    console.print()
    section("Connectivity Tests")

    with console.status("[accent]Testing Yahoo Finance …[/accent]"):
        try:
            from trading_ai.core.models import TimeFrame
            from trading_ai.data.providers.yfinance_provider import YFinanceProvider
            p   = YFinanceProvider(cache_ttl_seconds=0)
            df  = p.get_bars("AAPL", TimeFrame.D1,
                             start=datetime(2024, 1, 1), limit=5)
            price = float(df["close"].iloc[-1])
            success(f"Yahoo Finance: [green]online[/green]  AAPL last close: [accent]${price:.2f}[/accent]")
        except Exception as exc:
            warn(f"Yahoo Finance: [yellow]unavailable[/yellow] ({str(exc)[:60]})")

    # Alpaca test
    alpaca_key = env_data.get("ALPACA_API_KEY") or os.environ.get("ALPACA_API_KEY", "")
    if alpaca_key:
        with console.status("[accent]Testing Alpaca connection …[/accent]"):
            try:
                from trading_ai.brokers.alpaca import AlpacaBroker
                broker = AlpacaBroker()
                broker.connect()
                acct = broker.get_account()
                success(f"Alpaca: [green]connected[/green]  equity=[accent]${acct.equity:,.2f}[/accent]")
                positions = broker.get_positions()
                if positions:
                    table = Table(box=box.SIMPLE_HEAD,
                                  header_style=f"bold {PALETTE['accent']}",
                                  border_style=PALETTE['border'])
                    table.add_column("Symbol", style="bold")
                    table.add_column("Side")
                    table.add_column("Qty", justify="right")
                    table.add_column("Entry", justify="right")
                    table.add_column("Last", justify="right")
                    table.add_column("Unrealised", justify="right")
                    for pos in positions:
                        table.add_row(
                            pos.symbol,
                            pos.side.value.upper(),
                            f"{pos.quantity:.4f}",
                            f"{pos.avg_entry_price:.2f}",
                            f"{pos.last_price or 0:.2f}",
                            f"{pos.unrealised_pnl:+.2f}",
                        )
                    console.print(table)
            except Exception as exc:
                warn(f"Alpaca: [yellow]connection failed[/yellow] ({str(exc)[:60]})")
    else:
        info("Alpaca: [muted]not configured (no ALPACA_API_KEY)[/muted]")

    # ── 4. Saved ML models ────────────────────────────────────
    console.print()
    section("Saved ML Models")

    model_dir = Path("models/saved")
    if model_dir.exists():
        model_files = list(model_dir.glob("*.pkl")) + list(model_dir.glob("*.zip"))
        if model_files:
            for f in model_files:
                size = f.stat().st_size / 1024
                success(f"{f.name:30s} [muted]{size:.0f} KB[/muted]")
        else:
            info("[muted]No saved models found[/muted]")
            tip("Train a model: [highlight]trading-ai backtest --train-ml --symbol AAPL --start 2020-01-01[/highlight]")
    else:
        info("[muted]models/saved/ directory not yet created[/muted]")

    # ── 5. Recent backtests ───────────────────────────────────
    console.print()
    section("Recent Reports")

    report_dir = Path("reports")
    if report_dir.exists():
        reports = sorted(report_dir.glob("*.html"), key=lambda p: p.stat().st_mtime, reverse=True)
        if reports:
            for r in reports[:5]:
                mtime = datetime.fromtimestamp(r.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
                success(f"{r.name:45s} [muted]{mtime}[/muted]")
        else:
            info("[muted]No reports yet[/muted]")
    else:
        info("[muted]reports/ directory not yet created[/muted]")

    # ── Summary ───────────────────────────────────────────────
    console.print()
    rule()

    lines = ["[bold accent]Trading AI v1.0.0[/bold accent]"]
    lines.append(f"  Core packages: {'[green]OK[/green]' if all_core_ok else '[red]ISSUES[/red]'}")
    lines.append(f"  Config file  : {'[green]Found[/green]' if env_file.exists() else '[yellow]Not created[/yellow]'}")
    lines.append("")
    lines.append("  Run [highlight]trading-ai setup[/highlight] to configure  |  "
                 "[highlight]trading-ai demo[/highlight] to see it in action")

    console.print(Panel("\n".join(lines), border_style="accent", padding=(0, 2)))
    console.print()
