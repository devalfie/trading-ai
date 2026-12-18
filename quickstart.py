#!/usr/bin/env python3
"""
quickstart.py
=============
The single-file getting-started script for Trading AI.

Run this first:
    python quickstart.py

It will:
  1. Check that your Python version and packages are OK
  2. Run a 3-year AAPL backtest and print results
  3. Show you how to use the CLI commands
  4. Open the dashboard (optional)

No configuration needed — works out of the box.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

# ── Minimum Python version check (before any imports) ────────
if sys.version_info < (3, 11):
    print(f"\nPython 3.11+ required.  You have {sys.version.split()[0]}\n")
    sys.exit(1)

# ── Make sure the package is importable ──────────────────────
src_path = Path(__file__).parent / "src"
if src_path.exists() and str(src_path) not in sys.path:
    sys.path.insert(0, str(src_path))

# ── Rich availability guard ───────────────────────────────────
try:
    from rich.console import Console
    from rich.panel import Panel
    from rich.prompt import Confirm
    console = Console(highlight=False)
    HAS_RICH = True
except ImportError:
    HAS_RICH = False

def _print(msg: str) -> None:
    if HAS_RICH:
        console.print(msg)
    else:
        # Strip Rich markup for plain terminals
        import re
        print(re.sub(r'\[/?[a-zA-Z0-9 _#]+\]', '', msg))


# ══════════════════════════════════════════════════════════════
#  Step 0: Check dependencies
# ══════════════════════════════════════════════════════════════

REQUIRED = [
    "pandas", "numpy", "yfinance", "xgboost",
    "sklearn", "scipy", "plotly", "dash", "loguru", "rich", "click",
]

def check_deps() -> list[str]:
    missing = []
    for mod in REQUIRED:
        try:
            __import__(mod)
        except ImportError:
            missing.append(mod)
    return missing


def install_prompt(missing: list[str]) -> bool:
    _print(f"\n[yellow]⚠  Missing packages: {', '.join(missing)}[/yellow]")
    if not HAS_RICH:
        answer = input("\nInstall now? [y/N] ").strip().lower()
        return answer == "y"
    return Confirm.ask("\n  Install missing packages now?", default=True)


def install_packages(missing: list[str]) -> bool:
    cmd = [sys.executable, "-m", "pip", "install"] + missing + ["--break-system-packages", "-q"]
    _print(f"\n[accent]  Running: {' '.join(cmd)}[/accent]\n")
    result = subprocess.run(cmd)
    return result.returncode == 0


# ══════════════════════════════════════════════════════════════
#  Main quickstart flow
# ══════════════════════════════════════════════════════════════

def main() -> None:
    if HAS_RICH:
        from trading_ai.cli.ui import print_banner, rule, section, success, warn, error, tip, info
        print_banner("Quick Start Guide")
        rule()
    else:
        print("\n" + "═" * 60)
        print("  TRADING AI — Quick Start")
        print("═" * 60 + "\n")

    # ── Dependency check ─────────────────────────────────────
    _print("\n[section]Step 1 — Checking dependencies …[/section]")
    missing = check_deps()

    if missing:
        if install_prompt(missing):
            ok = install_packages(missing)
            if not ok:
                _print("\n[red]Installation failed.[/red]")
                _print("Try manually:  [highlight]pip install -e '.' --break-system-packages[/highlight]")
                sys.exit(1)
            _print("\n[green]✓ Packages installed![/green]")
        else:
            _print("\n[yellow]Skipped. Some features may not work.[/yellow]")
    else:
        _print("[green]✓ All core packages present[/green]")

    # ── Re-import with rich UI now guaranteed ─────────────────
    try:
        from trading_ai.cli.ui import (
            ascii_equity_curve, console, info, metrics_table,
            rule, section, success, tip, warn, error, print_banner,
        )
    except ImportError as exc:
        print(f"\n❌ Cannot import trading_ai: {exc}")
        print("   Make sure you ran:  pip install -e .  from the project root")
        sys.exit(1)

    # ── Full demo ─────────────────────────────────────────────
    _print("")
    section("Step 2 — Running live demo")
    _print("[muted]  This downloads real AAPL data and runs a full backtest.[/muted]\n")

    try:
        from trading_ai.cli.demo import run_demo
        run_demo(symbol="AAPL", since="2021-01-01")
    except Exception as exc:
        error(f"Demo failed: {exc}")
        _print("[muted]  Tip: check your internet connection and try again.[/muted]")

    # ── CLI cheatsheet ────────────────────────────────────────
    from rich.table import Table
    import rich.box as box

    t = Table(
        title="CLI Command Reference",
        box=box.ROUNDED,
        border_style="#30363d",
        header_style="bold #00d4ff",
        title_style="bold #00d4ff",
        show_lines=True,
        expand=False,
    )
    t.add_column("Command",    style="bold", min_width=18)
    t.add_column("What it does",             min_width=36)
    t.add_column("Example",    style="#8b949e", min_width=46)

    commands = [
        ("demo",      "Zero-config full walkthrough (you just saw this)",
                      "trading-ai demo"),
        ("setup",     "Interactive broker + API key configuration wizard",
                      "trading-ai setup"),
        ("status",    "Health check — packages, connectivity, saved models",
                      "trading-ai status"),
        ("analyse",   "Instant signal + regime analysis for any symbol",
                      "trading-ai analyse AAPL\ntrading-ai analyse BTC-USD --days 90"),
        ("backtest",  "Full backtest with optional ML + walk-forward + Monte Carlo",
                      "trading-ai backtest --symbol AAPL --start 2022-01-01\n"
                      "trading-ai backtest --symbol NVDA --train-ml --walk-forward"),
        ("run",       "Paper / live trading engine with optional dashboard",
                      "trading-ai run --symbols AAPL,MSFT --paper\n"
                      "trading-ai run --symbols AAPL --paper --with-dashboard"),
        ("dashboard", "Standalone monitoring dashboard (no engine required)",
                      "trading-ai dashboard --port 8050"),
    ]
    for cmd, desc, example in commands:
        t.add_row(cmd, desc, example)

    console.print(t)

    # ── Next steps ────────────────────────────────────────────
    console.print(Panel(
        "\n".join([
            "  1. Configure your broker:    [highlight]trading-ai setup[/highlight]",
            "  2. Analyse a symbol:         [highlight]trading-ai analyse NVDA[/highlight]",
            "  3. Run a backtest:           [highlight]trading-ai backtest --symbol TSLA --start 2022-01-01[/highlight]",
            "  4. Paper trade live:         [highlight]trading-ai run --symbols AAPL,MSFT --paper --with-dashboard[/highlight]",
            "  5. Get full help:            [highlight]trading-ai --help[/highlight]",
            "",
            "  [muted]Documentation: README.md  |  Tests: pytest tests/unit/[/muted]",
        ]),
        title="[bold accent]🚀 You're ready!  Here's what to do next:[/bold accent]",
        border_style="#00d4ff",
        padding=(1, 2),
    ))
    console.print()


if __name__ == "__main__":
    main()
