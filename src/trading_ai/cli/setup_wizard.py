"""
trading_ai.cli.setup_wizard
=============================
Interactive first-run setup wizard.

Guides the user through:
  1. Dependency check
  2. Broker selection & API key entry
  3. Risk parameter configuration
  4. .env file generation
  5. Quick connectivity test

Usage:
    trading-ai setup
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import click
from rich.panel import Panel
from rich.prompt import Confirm, IntPrompt, Prompt

from trading_ai.cli.ui import (
    PALETTE, console, error, info, rule, section, success, tip, warn,
    print_banner,
)


# ── Dependency catalogue ──────────────────────────────────────

CORE_DEPS = [
    ("pandas",     "Data manipulation"),
    ("numpy",      "Numerical computing"),
    ("yfinance",   "Market data (Yahoo Finance)"),
    ("xgboost",    "ML — Gradient boosting"),
    ("sklearn",    "ML — Preprocessing / CV"),
    ("scipy",      "Statistical analysis"),
    ("plotly",     "Charts"),
    ("dash",       "Dashboard"),
    ("loguru",     "Logging"),
    ("tenacity",   "Retry logic"),
    ("rich",       "Terminal UI"),
    ("click",      "CLI framework"),
]

OPTIONAL_DEPS = [
    ("torch",                "Deep learning (LSTM / Transformer)"),
    ("stable_baselines3",    "Reinforcement learning (PPO)"),
    ("lightgbm",             "ML — LightGBM"),
    ("alpaca_trade_api",     "Alpaca Markets broker"),
    ("vaderSentiment",       "News sentiment analysis"),
    ("shap",                 "ML explainability (SHAP values)"),
    ("optuna",               "Hyperparameter tuning"),
    ("PyPortfolioOpt",       "Portfolio optimisation"),
]


def _check_deps() -> tuple[list[str], list[str]]:
    installed, missing = [], []
    for mod, _ in CORE_DEPS:
        try:
            __import__(mod)
            installed.append(mod)
        except ImportError:
            missing.append(mod)
    return installed, missing


def _check_optional() -> dict[str, bool]:
    result = {}
    for mod, _ in OPTIONAL_DEPS:
        try:
            __import__(mod)
            result[mod] = True
        except ImportError:
            result[mod] = False
    return result


# ── Broker configs ────────────────────────────────────────────

BROKERS = {
    "1": {
        "name":    "Alpaca Markets",
        "desc":    "US stocks & crypto. Free paper trading. Recommended for beginners.",
        "vars":    ["ALPACA_API_KEY", "ALPACA_SECRET_KEY"],
        "default_url": "https://paper-api.alpaca.markets",
        "url_var": "ALPACA_BASE_URL",
        "signup":  "https://alpaca.markets",
    },
    "2": {
        "name":    "Paper (no broker — built-in simulation)",
        "desc":    "No API keys needed. Simulates trades locally. Great for backtesting.",
        "vars":    [],
        "signup":  None,
    },
    "3": {
        "name":    "Interactive Brokers (TWS)",
        "desc":    "Professional-grade. Requires TWS or IB Gateway running locally.",
        "vars":    ["IB_HOST", "IB_PORT", "IB_CLIENT_ID"],
        "signup":  "https://www.interactivebrokers.com",
    },
    "4": {
        "name":    "Binance (Crypto)",
        "desc":    "Spot & futures crypto trading.",
        "vars":    ["BINANCE_API_KEY", "BINANCE_SECRET_KEY"],
        "signup":  "https://www.binance.com",
    },
}


# ══════════════════════════════════════════════════════════════
#  Wizard
# ══════════════════════════════════════════════════════════════

def run_setup_wizard(env_path: Path) -> None:
    """Run the full interactive setup wizard."""
    console.clear()
    print_banner("First-Run Setup Wizard")
    rule("Step 1 of 5 — Dependency Check")

    # 1. Dependency check
    section("Checking core dependencies …")
    installed, missing = _check_deps()
    for mod, desc in CORE_DEPS:
        if mod in installed:
            success(f"{mod:25s} [muted]{desc}[/muted]")
        else:
            error(f"{mod:25s} [red]MISSING — {desc}[/red]")

    if missing:
        console.print()
        warn(f"{len(missing)} core package(s) missing.")
        tip(f"Fix with: [accent]pip install {' '.join(missing)} --break-system-packages[/accent]")
        if not Confirm.ask("\nContinue setup anyway?", default=False):
            return

    console.print()
    section("Optional packages:")
    opt_status = _check_optional()
    for mod, desc in OPTIONAL_DEPS:
        icon = "[green]✓[/green]" if opt_status[mod] else "[muted]○[/muted]"
        status = "installed" if opt_status[mod] else "[muted]not installed[/muted]"
        console.print(f"  {icon} {mod:30s} {desc} — {status}")

    if not all(opt_status.values()):
        console.print()
        tip("Install all optional packages with: [accent]pip install 'trading-ai[all]' --break-system-packages[/accent]")

    console.print()
    rule("Step 2 of 5 — Broker Selection")

    # 2. Broker selection
    section("Choose your broker:")
    for key, b in BROKERS.items():
        console.print(f"  [accent]{key}[/accent]  {b['name']}")
        console.print(f"     [muted]{b['desc']}[/muted]")
        if b.get("signup"):
            console.print(f"     Sign up: [highlight]{b['signup']}[/highlight]")
        console.print()

    broker_choice = Prompt.ask(
        "  Your choice", choices=list(BROKERS.keys()), default="2"
    )
    broker = BROKERS[broker_choice]

    env_vars: dict[str, str] = {}

    console.print()
    rule("Step 3 of 5 — API Keys")

    # 3. API keys
    if broker["vars"]:
        section(f"Enter your {broker['name']} credentials:")
        info("Keys are stored in .env and never shared.\n")

        for var in broker["vars"]:
            existing = os.environ.get(var, "")
            display  = f"[muted](current: {existing[:6]}…)[/muted]" if existing else ""
            val = Prompt.ask(
                f"  {var} {display}",
                default=existing,
                password="SECRET" in var or "KEY" in var,
            )
            env_vars[var] = val

        if "url_var" in broker:
            use_live = Confirm.ask("\n  Use LIVE trading? (No = paper trading)", default=False)
            env_vars[broker["url_var"]] = (
                "https://api.alpaca.markets"
                if use_live else broker["default_url"]
            )
            if use_live:
                console.print()
                warn("You selected [red]LIVE trading[/red]. Real money will be at risk.")
                if not Confirm.ask("  Are you sure?", default=False):
                    env_vars[broker["url_var"]] = broker["default_url"]
                    success("Switched back to paper trading.")
    else:
        success(f"{broker['name']} selected — no API keys required.")

    # Optional: News API
    console.print()
    wants_news = Confirm.ask("\n  Add NewsAPI for sentiment analysis? (free at newsapi.org)", default=False)
    if wants_news:
        news_key = Prompt.ask("  NEWS_API_KEY", password=True)
        env_vars["NEWS_API_KEY"] = news_key

    console.print()
    rule("Step 4 of 5 — Risk Parameters")

    # 4. Risk params
    section("Risk configuration (press Enter for safe defaults):")
    console.print()

    risk_params = {
        "INITIAL_CAPITAL":          ("Starting capital ($)", "100000"),
        "MAX_DAILY_LOSS_PCT":       ("Max daily loss % (e.g. 0.02 = 2%)", "0.02"),
        "MAX_WEEKLY_LOSS_PCT":      ("Max weekly loss % (e.g. 0.05 = 5%)", "0.05"),
        "MAX_POSITION_SIZE_PCT":    ("Max position size % (e.g. 0.05 = 5%)", "0.05"),
        "MAX_PORTFOLIO_EXPOSURE_PCT": ("Max total exposure % (e.g. 0.80 = 80%)", "0.80"),
    }

    for var, (label, default) in risk_params.items():
        existing = os.environ.get(var, default)
        val = Prompt.ask(f"  {label}", default=existing)
        env_vars[var] = val

    console.print()
    rule("Step 5 of 5 — Saving Configuration")

    # 5. Save .env
    env_path = Path(env_path)
    if env_path.exists():
        warn(f"{env_path} already exists.")
        if not Confirm.ask("  Overwrite?", default=False):
            console.print()
            info("Setup cancelled — existing .env untouched.")
            return

    env_content = _build_env(broker, env_vars)
    env_path.write_text(env_content, encoding="utf-8")
    success(f"Configuration saved to [highlight]{env_path}[/highlight]")

    # Summary panel
    console.print()
    console.print(Panel(
        "\n".join([
            f"  [accent]Broker    :[/accent] {broker['name']}",
            f"  [accent]Capital   :[/accent] ${env_vars.get('INITIAL_CAPITAL', '100000')}",
            f"  [accent]Daily Loss:[/accent] {float(env_vars.get('MAX_DAILY_LOSS_PCT', 0.02))*100:.0f}% limit",
            f"  [accent]Config    :[/accent] {env_path}",
        ]),
        title="[bold accent]✓ Setup Complete[/bold accent]",
        border_style="green",
        padding=(1, 2),
    ))

    console.print()
    section("What to do next:")
    console.print("  [accent]1.[/accent] Run a quick demo:")
    console.print("     [highlight]trading-ai demo[/highlight]\n")
    console.print("  [accent]2.[/accent] Backtest a symbol:")
    console.print("     [highlight]trading-ai backtest --symbol AAPL --start 2022-01-01[/highlight]\n")
    console.print("  [accent]3.[/accent] Start paper trading:")
    console.print("     [highlight]trading-ai run --symbols AAPL,MSFT --paper --with-dashboard[/highlight]\n")
    console.print("  [accent]4.[/accent] Check system health:")
    console.print("     [highlight]trading-ai status[/highlight]\n")


def _build_env(broker: dict, env_vars: dict[str, str]) -> str:
    lines = [
        "# Trading AI — Environment Configuration",
        "# Generated by: trading-ai setup",
        f"# Broker: {broker['name']}",
        "",
        "# ── Application ────────────────────────────",
        "TRADING_AI_ENV=development",
        "TRADING_AI_LOG_LEVEL=INFO",
        "TRADING_AI_LOG_FILE=logs/trading.log",
        "",
        "# ── Broker ──────────────────────────────────",
    ]

    for var in broker.get("vars", []):
        val = env_vars.get(var, "")
        lines.append(f"{var}={val}")

    if "url_var" in broker and broker["url_var"] in env_vars:
        lines.append(f"{broker['url_var']}={env_vars[broker['url_var']]}")

    lines += [
        "",
        "# ── News / Sentiment ────────────────────────",
        f"NEWS_API_KEY={env_vars.get('NEWS_API_KEY', '')}",
        "",
        "# ── Portfolio ───────────────────────────────",
        f"INITIAL_CAPITAL={env_vars.get('INITIAL_CAPITAL', '100000')}",
        "BASE_CURRENCY=USD",
        "",
        "# ── Risk Limits ─────────────────────────────",
        f"MAX_DAILY_LOSS_PCT={env_vars.get('MAX_DAILY_LOSS_PCT', '0.02')}",
        f"MAX_WEEKLY_LOSS_PCT={env_vars.get('MAX_WEEKLY_LOSS_PCT', '0.05')}",
        f"MAX_POSITION_SIZE_PCT={env_vars.get('MAX_POSITION_SIZE_PCT', '0.05')}",
        f"MAX_PORTFOLIO_EXPOSURE_PCT={env_vars.get('MAX_PORTFOLIO_EXPOSURE_PCT', '0.80')}",
        "MAX_LEVERAGE=2.0",
        "",
        "# ── Dashboard ───────────────────────────────",
        "DASHBOARD_HOST=127.0.0.1",
        "DASHBOARD_PORT=8050",
        "DASHBOARD_DEBUG=false",
    ]

    return "\n".join(lines) + "\n"
