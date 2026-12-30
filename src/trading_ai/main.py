"""
trading_ai.main
================
CLI entry point.

Commands
--------
  demo      Zero-config demo — see the whole system in 20 seconds
  setup     Interactive first-run configuration wizard
  status    Health check — packages, connectivity, saved models
  analyse   Instant signal analysis for any symbol
  backtest  Full historical backtest with optional ML training
  run       Live / paper trading engine
  history   Saved trades, positions and balances
  dashboard Launch the monitoring dashboard (standalone)
  mobile-token  Generate a token for the private phone API

Examples
--------
  trading-ai demo
  trading-ai setup
  trading-ai status
  trading-ai analyse AAPL
  trading-ai backtest --symbol AAPL --start 2022-01-01 --train-ml
  trading-ai run --symbols AAPL,MSFT --paper --with-dashboard
  trading-ai dashboard --port 8050
"""

from __future__ import annotations

import contextlib
import os
import re
import sys
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn

import click

from trading_ai.cli.ui import console, error, info, print_banner, rule, section, success, tip, warn


def _load_env_file(env_path: Path | str = ".env") -> None:
    path = Path(env_path)
    if not path.exists():
        return

    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if value[:1] in ('"', "'") and value[1:].find(value[0]) != -1:
            value = value[1:1 + value[1:].find(value[0])]   # quoted: keep as-is
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()  # drop inline comment
        if key and key not in os.environ:
            os.environ[key] = value


# ── Logging ──────────────────────────────────────────────────

def _configure_logging(log_level: str = "WARNING", log_file: str | None = None) -> None:
    # Human-readable console by default; TRADING_AI_LOG_JSON=1 → JSON lines
    # (console and file) with cycle/order ids for a log shipper.
    from trading_ai.observability.logging import configure_logging
    configure_logging(log_level, log_file)


# ── Root group ────────────────────────────────────────────────

@click.group(
    help="🤖 Trading AI — Professional Autonomous Trading Platform",
    context_settings={"help_option_names": ["-h", "--help"], "max_content_width": 100},
)
@click.option("--log-level", default="WARNING",
              type=click.Choice(["DEBUG", "INFO", "WARNING", "ERROR"]),
              help="Log verbosity (default: WARNING — quiet)")
@click.option("--log-file", default=None, metavar="PATH",
              help="Write full DEBUG log to file")
@click.pass_context
def cli(ctx: click.Context, log_level: str, log_file: str | None) -> None:
    ctx.ensure_object(dict)
    ctx.obj["log_level"] = log_level
    from trading_ai.settings import SecretFileError, bootstrap

    try:
        # Loads .env, fills *_FILE secrets and masks secret values in logs.
        bootstrap()
    except SecretFileError as exc:
        raise click.ClickException(str(exc)) from None
    _configure_logging(log_level, log_file)


# ══════════════════════════════════════════════════════════════
#  DEMO
# ══════════════════════════════════════════════════════════════

@cli.command()
@click.option("--symbol", default="AAPL", show_default=True,
              help="Ticker to demo with")
@click.option("--since",  default="2021-01-01", show_default=True,
              help="Start date (YYYY-MM-DD)")
def demo(symbol: str, since: str) -> None:
    """
    🎬 Zero-config live demo — the whole system in ~20 seconds.

    \b
    Downloads real market data, detects the market regime,
    generates AI signals, runs a full backtest, shows an equity
    curve, and prints sample trade explanations — all with no
    configuration needed.

    \b
    Examples:
      trading-ai demo
      trading-ai demo --symbol MSFT --since 2022-01-01
    """
    from trading_ai.cli.demo import run_demo
    run_demo(symbol=symbol.upper(), since=since)


# ══════════════════════════════════════════════════════════════
#  SETUP
# ══════════════════════════════════════════════════════════════

@cli.command()
@click.option("--env-file", default=".env", show_default=True, metavar="PATH",
              help="Path to write the .env configuration file")
def setup(env_file: str) -> None:
    """
    🔧 Interactive first-run configuration wizard.

    \b
    Walks you through:
      • Dependency check
      • Broker selection (Alpaca, IB, Binance, paper-only)
      • API key entry
      • Risk parameter configuration
      • .env file generation and test

    \b
    Example:
      trading-ai setup
      trading-ai setup --env-file /etc/trading/.env
    """
    from trading_ai.cli.setup_wizard import run_setup_wizard
    run_setup_wizard(env_path=Path(env_file))


# ══════════════════════════════════════════════════════════════
#  STATUS
# ══════════════════════════════════════════════════════════════

@cli.command()
@click.option("--env-file", default=".env", show_default=True, metavar="PATH",
              help="Path to .env configuration file")
def status(env_file: str) -> None:
    """
    🩺 System health check.

    \b
    Shows:
      • Which Python packages are installed / missing
      • Configured broker and API keys
      • Live connectivity test (Yahoo Finance, Alpaca)
      • Saved ML models
      • Recent backtest reports

    \b
    Example:
      trading-ai status
    """
    from trading_ai.cli.status import run_status
    run_status(env_path=Path(env_file))


# ══════════════════════════════════════════════════════════════
#  ANALYSE
# ══════════════════════════════════════════════════════════════

@cli.command()
@click.argument("symbol")
@click.option("--days", default=365, show_default=True,
              help="Lookback period in trading days")
@click.option("--timeframe", default="1d",
              type=click.Choice(["1m","5m","15m","1h","4h","1d"]),
              help="Bar resolution")
def analyse(symbol: str, days: int, timeframe: str) -> None:
    """
    📊 Instant signal analysis for SYMBOL — no backtesting, just signals.

    \b
    Detects market regime, runs all indicators, and shows a full
    signal breakdown with confidence scores for each component.

    \b
    Examples:
      trading-ai analyse AAPL
      trading-ai analyse BTC-USD --days 90 --timeframe 1h
      trading-ai analyse EURUSD=X
    """
    from trading_ai.analysis.market_regime import detect_regime
    from trading_ai.core.models import TimeFrame
    from trading_ai.data import default_provider
    from trading_ai.engine.signal_generator import GeneratorConfig, SignalGenerator

    tf_map = {"1m": TimeFrame.M1, "5m": TimeFrame.M5, "15m": TimeFrame.M15,
              "1h": TimeFrame.H1, "4h": TimeFrame.H4, "1d": TimeFrame.D1}
    tf     = tf_map.get(timeframe, TimeFrame.D1)
    sym    = symbol.upper()

    print_banner(f"Signal Analysis — {sym}")
    rule()

    provider = default_provider(cache_ttl_seconds=60)
    start    = datetime.utcnow() - timedelta(days=days)

    with console.status(f"[accent]Downloading {sym} data …[/accent]"):
        try:
            df = provider.get_bars(sym, tf, start=start)
        except Exception as exc:
            error(f"Data download failed: {exc}")
            tip("Check the symbol and try again. Crypto format: BTC-USD, Forex: EURUSD=X")
            return

    success(f"[accent]{len(df):,}[/accent] bars loaded  "
            f"([muted]{df.index[0].date()} → {df.index[-1].date()}[/muted])")

    # Regime
    console.print()
    section("Market Regime")
    regime = detect_regime(df)
    ICONS  = {"trending_bull": "🐂", "trending_bear": "🐻", "sideways": "➡️ ",
               "high_volatility": "⚡", "low_volatility": "😴", "unknown": "❓"}
    icon   = ICONS.get(regime.regime.value, "●")
    console.print(f"  {icon}  [bold accent]{regime.regime.value.replace('_',' ').title()}[/bold accent]  "
                  f"[muted]confidence {regime.confidence:.0%}[/muted]")

    # Signal
    console.print()
    section("AI Signal")
    gen    = SignalGenerator(sym, config=GeneratorConfig(min_composite_score=0.01))
    signal = gen.generate(df_primary=df)

    if signal:
        console.print(signal.explain())
    else:
        warn("No directional signal at this time.")
        info("The market may be in a neutral / ambiguous state.")

    console.print()
    rule()
    console.print()


# ══════════════════════════════════════════════════════════════
#  BACKTEST
# ══════════════════════════════════════════════════════════════

@cli.command()
@click.option("--symbol",   default="AAPL",       show_default=True, help="Ticker symbol")
@click.option("--start",    default="2022-01-01",  show_default=True, help="Start date YYYY-MM-DD")
@click.option("--end",      default=None,           help="End date YYYY-MM-DD (default: today)")
@click.option("--capital",  default=100_000.0,     show_default=True, help="Starting capital ($)")
@click.option("--output",   default="reports",     show_default=True, help="Output directory")
@click.option("--train-ml", is_flag=True, default=False, help="Train XGBoost before backtest")
@click.option("--walk-forward", is_flag=True, default=False, help="Walk-forward validation")
@click.option("--monte-carlo",  is_flag=True, default=False, help="Monte Carlo simulation (1000 paths)")
@click.option("--html/--no-html", default=True, help="Save HTML report (default: yes)")
def backtest(
    symbol: str, start: str, end: str | None, capital: float,
    output: str, train_ml: bool, walk_forward: bool, monte_carlo: bool, html: bool,
) -> None:
    """
    📈 Full historical backtest with performance report.

    \b
    Downloads data, trains optional ML models, runs bar-by-bar
    simulation with realistic costs, and saves an HTML report
    with interactive Plotly charts.

    \b
    Examples:
      trading-ai backtest --symbol AAPL --start 2022-01-01
      trading-ai backtest --symbol NVDA --start 2020-01-01 --train-ml --walk-forward
      trading-ai backtest --symbol BTC-USD --start 2021-01-01 --monte-carlo
    """
    from trading_ai.backtesting.backtester import BacktestConfig, Backtester
    from trading_ai.backtesting.reporter import BacktestReporter
    from trading_ai.core.models import TimeFrame
    from trading_ai.data import default_provider
    from trading_ai.engine.signal_generator import GeneratorConfig, SignalGenerator

    sym = symbol.upper()
    print_banner(f"Backtest — {sym}")
    rule()

    info(f"Period  : {start} → {end or 'today'}")
    info(f"Capital : ${capital:,.0f}")
    info(f"Options : {'ML ' if train_ml else ''}{'Walk-forward ' if walk_forward else ''}{'Monte-Carlo' if monte_carlo else ''}")
    console.print()

    provider = default_provider(cache_ttl_seconds=300, disk_cache=True)
    start_dt = datetime.fromisoformat(start)
    end_dt   = datetime.fromisoformat(end) if end else datetime.utcnow()

    with console.status("[accent]Downloading data …[/accent]"):
        try:
            df = provider.get_bars(sym, TimeFrame.D1, start=start_dt, end=end_dt)
        except Exception as exc:
            error(f"Data download failed: {exc}")
            return

    success(f"[accent]{len(df):,}[/accent] bars  [muted]{df.index[0].date()} → {df.index[-1].date()}[/muted]")

    if len(df) < 250:
        error("Not enough data — need ≥ 250 bars. Try an earlier start date.")
        return

    # Optional ML
    ensemble = None
    if train_ml:
        section("Training ML Ensemble")
        from trading_ai.models.ensemble import ModelEnsemble, WeightingStrategy
        from trading_ai.models.xgboost_model import XGBoostModel

        train_size = int(len(df) * 0.7)
        xgb        = XGBoostModel(name="xgb", lookback=min(800, train_size - 50))
        ensemble   = ModelEnsemble([xgb], strategy=WeightingStrategy.CONFIDENCE)

        with console.status("[accent]Training XGBoost (walk-forward CV) …[/accent]"):
            try:
                metrics = ensemble.train(df.head(train_size))
                success(f"CV accuracy: [accent]{metrics.get('xgb_cv_accuracy', 0):.1%}[/accent]  "
                        f"features: [accent]{int(metrics.get('xgb_n_features', 0))}[/accent]")
            except Exception as exc:
                warn(f"ML training failed: {exc} — continuing without ML")
                ensemble = None

    gen    = SignalGenerator(sym, ml_ensemble=ensemble,
                             config=GeneratorConfig(min_composite_score=0.15))
    config = BacktestConfig(initial_capital=capital, warmup_bars=200)
    bt     = Backtester(gen, config)

    import time
    section("Running Simulation")
    t0 = time.time()

    if walk_forward:
        with console.status("[accent]Running walk-forward validation …[/accent]"):
            reports = bt.walk_forward(df, n_periods=3)
        success(f"Walk-forward complete: [accent]{len(reports)}[/accent] out-of-sample periods")
        report = reports[-1] if reports else None
        for i, r in enumerate(reports):
            console.print(f"  Period {i+1}: "
                          f"return=[accent]{r.metrics.total_return:+.2%}[/accent]  "
                          f"sharpe=[accent]{r.metrics.sharpe_ratio:.2f}[/accent]  "
                          f"trades=[accent]{r.metrics.total_trades}[/accent]")
    else:
        # If ML was trained on the first 70%, only score the unseen 30% —
        # otherwise the model is graded on data it memorised.
        trade_start = int(len(df) * 0.7) if ensemble is not None else None
        if trade_start is not None:
            info(f"Scoring out-of-sample only: from {df.index[trade_start].date()} (ML never saw these bars)")
        with console.status("[accent]Running bar-by-bar simulation …[/accent]"):
            report = bt.run(df, symbol=sym, trade_start=trade_start)

    if report is None:
        error("No results generated.")
        return

    elapsed = time.time() - t0
    success(f"Done in [accent]{elapsed:.1f}s[/accent]  "
            f"([accent]{len(df)/elapsed:.0f}[/accent] bars/sec)")

    # Results table
    console.print()
    section("Results")
    m = report.metrics
    from trading_ai.cli.ui import ascii_equity_curve, metrics_table
    console.print(metrics_table({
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
    }, title=f"Backtest — {sym}  {start} → {end or 'today'}"))

    if report.benchmark_return is not None:
        edge = report.excess_return or 0.0
        color = "green" if edge >= 0 else "red"
        info(f"Buy & hold  : [accent]{report.benchmark_return:+.2%}[/accent]   "
             f"AI vs hold: [{color}]{edge:+.2%}[/{color}]   "
             f"time in market: [accent]{(report.exposure or 0):.0%}[/accent]")

    # Equity curve
    console.print()
    console.print(ascii_equity_curve(report.equity_curve.tolist(), width=64, height=10))

    # Monte Carlo
    if monte_carlo and not report.trades.empty and len(report.trades) >= 5:
        console.print()
        section("Monte Carlo (1000 paths)")
        with console.status("[accent]Resampling …[/accent]"):
            mc = bt.monte_carlo(report.trades, n_sims=1000, initial_capital=capital)
        if mc:
            color = "green" if mc.get("median_final", 0) >= capital else "red"
            success(f"Median end equity : [{color}]${mc['median_final']:>12,.0f}[/{color}]")
            info(   f"5th  percentile   : [red]${mc['p5_final']:>12,.0f}[/red]")
            info(   f"95th percentile   : [green]${mc['p95_final']:>12,.0f}[/green]")
            info(   f"Prob of profit    : [accent]{mc['prob_profit']:.1%}[/accent]")

    # Save report
    reporter  = BacktestReporter()
    out_dir   = Path(output)
    csv_path  = reporter.save_csv(report, out_dir / f"trades_{sym}_{start}.csv")

    if html:
        html_path = reporter.save_html(report, out_dir / f"backtest_{sym}_{start}.html")
        console.print()
        success(f"HTML report → [highlight]{html_path}[/highlight]")
        tip(f"Open in browser: [highlight]python -m http.server 8080 --directory {out_dir}[/highlight]")

    success(f"Trade log   → [highlight]{csv_path}[/highlight]")
    console.print()


def _standby_alert(message: str) -> None:
    """Phone alert (ntfy, if configured) when a standby engine takes over."""
    from trading_ai.notify.base import Alert
    from trading_ai.notify.ntfy import NtfyNotifier
    ntfy = NtfyNotifier.from_env()
    if ntfy is not None:
        ntfy.send(Alert(title="Standby engine took over", message=message,
                        priority="high", tags=("warning",), kind="standby"))


# ══════════════════════════════════════════════════════════════
#  RUN
# ══════════════════════════════════════════════════════════════

@cli.command()
@click.option("--symbols",  default="AAPL,MSFT",  show_default=True,
              help="Comma-separated list of tickers")
@click.option("--broker", "broker_name", type=click.Choice(["paper","alpaca"]), default="paper",
              help="Broker to use for live trading")
@click.option("--paper/--live", default=True,
              help="Use paper trading mode (default) or live mode")
@click.option("--trade/--no-trade", default=True,
              help="Enable or disable live order submission")
@click.option("--allow-short/--no-short", default=False,
              help="Open short positions on sell signals (default: off; a sell signal "
                   "still closes an open long)")
@click.option("--capital",  default=100_000.0,    show_default=True, help="Starting capital ($)")
@click.option("--timeframe", default="1d",   # what every backtest is run on
              type=click.Choice(["15m","1h","4h","1d"]),
              help="Trading timeframe")
@click.option("--with-dashboard", is_flag=True, default=False,
              help="Launch dashboard at http://localhost:8050")
@click.option("--confirm-live", is_flag=True, default=False,
              help="Skip the interactive prompt and confirm real-money trading "
                   "(for unattended starts). Only used with --broker alpaca --live.")
@click.option("--with-api", is_flag=True, default=False,
              help="Start the private phone API (needs TRADING_API_TOKEN)")
@click.option("--api-host", default=None, metavar="HOST",
              help="API bind address: 127.0.0.1 (default) or your 100.x Tailscale IP")
@click.option("--api-port", default=None, type=int, metavar="PORT",
              help="API port (default 8765)")
@click.option("--db", "db_url", default=None, envvar="TRADING_AI_DATABASE_URL",
              help="Database URL for trade history "
                   "[default: sqlite:///data/trading.db, env TRADING_AI_DATABASE_URL]")
@click.option("--no-db", is_flag=True, default=False,
              help="Don't save trades and balances to the database")
@click.option("--paper-book", default=None, metavar="NAME", envvar="TRADING_AI_PAPER_BOOK",
              help="Keep a persistent paper account under this name: cash and positions "
                   "are restored from the database on every start (paper broker only)")
@click.option("--flatten-on-exit", is_flag=True, default=False,
              help="Close every position when the engine stops (default: keep them)")
@click.option("--standby", is_flag=True, default=False, envvar="TRADING_AI_STANDBY",
              help="Hot standby: wait until the engine already running this book stops "
                   "renewing its lease, then take over (needs a database and a real broker "
                   "or --paper-book)")
def run(symbols: str, broker_name: str, paper: bool, trade: bool, allow_short: bool,
        capital: float, timeframe: str, with_dashboard: bool, confirm_live: bool,
        with_api: bool, api_host: str | None, api_port: int | None,
        db_url: str | None, no_db: bool, paper_book: str | None,
        flatten_on_exit: bool, standby: bool = False) -> None:
    """
    🚀 Start the live trading engine (paper or live).

    \b
    Runs a continuous loop: fetches the latest bar for each symbol,
    generates signals, validates risk, and submits orders. Press
    Ctrl+C to stop cleanly.

    \b
    Examples:
      trading-ai run --symbols AAPL --paper --with-dashboard
      trading-ai run --symbols AAPL,MSFT,NVDA --paper --timeframe 1h
      trading-ai run --symbols BTC-USD --paper --timeframe 15m
    """

    from trading_ai.brokers.alpaca import AlpacaBroker
    from trading_ai.brokers.base import AbstractBroker
    from trading_ai.brokers.paper import PaperBroker
    from trading_ai.core.events import EventBus
    from trading_ai.core.models import RiskParameters, TimeFrame
    from trading_ai.data import default_provider
    from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig
    from trading_ai.engine.exits import ExitConfig, ExitManager
    from trading_ai.engine.signal_generator import GeneratorConfig, SignalGenerator
    from trading_ai.risk.limits import TradingLimits

    symbol_list = [s.strip().upper() for s in symbols.split(",")]
    tf_map      = {"15m": TimeFrame.M15, "1h": TimeFrame.H1,
                   "4h": TimeFrame.H4,   "1d": TimeFrame.D1}
    tf          = tf_map.get(timeframe, TimeFrame.D1)
    interval    = tf.seconds
    paper_mode  = broker_name == "paper" or paper

    print_banner(f"{broker_name.upper()} Trading Engine")
    rule()
    info(f"Broker   : {broker_name}")
    info(f"Symbols  : {', '.join(symbol_list)}")
    info(f"Capital  : ${capital:,.0f}")
    info(f"Timeframe: {timeframe}  (refresh every {interval}s)")
    info(f"Trading  : {'enabled' if trade else 'disabled'}")
    info(f"Shorting : {'enabled' if allow_short else 'disabled'}")
    if broker_name == "alpaca":
        if paper_mode:
            success("Mode: [green]ALPACA PAPER TRADING[/green]")
        else:
            warn("Mode: [red]ALPACA LIVE TRADING[/red] — real money at risk!")
            from trading_ai.core.safety import confirm_live_trading
            if not confirm_live_trading(confirm_live):
                error("Live trading not confirmed. Nothing was started.")
                tip("Run with --paper, or pass --confirm-live for unattended starts.")
                sys.exit(1)
            success("Live trading confirmed.")
    else:
        success("Mode: [green]PAPER BROKER[/green] — no real orders will be placed")
    console.print()

    event_bus  = EventBus()
    provider   = default_provider(cache_ttl_seconds=60)
    if broker_name == "alpaca":
        alpaca_base_url = (
            "https://paper-api.alpaca.markets"
            if paper_mode
            else "https://api.alpaca.markets"
        )
        try:
            broker_instance: AbstractBroker = AlpacaBroker(base_url=alpaca_base_url,
                                                         allow_short=allow_short)
        except Exception as exc:
            _start_failed(f"Alpaca broker setup failed: {exc}")
    else:
        broker_instance = PaperBroker(initial_capital=capital)

    try:
        broker_instance.connect()
    except Exception as exc:
        _start_failed(f"Broker connection failed: {exc}")
    if broker_name == "alpaca" and not paper_mode:
        from trading_ai.governance.proof import lock_live_account
        refusal = lock_live_account(
            broker_instance, db_url=db_url, no_db=no_db, symbols=symbol_list,
            timeframe=timeframe, allow_short=allow_short,
            alert=lambda m: _governance_alert("Real money: sell-only", m))
        if refusal:
            _start_failed(refusal)

    broker: AbstractBroker = broker_instance
    if broker_name != "paper":
        try:
            capital = _account_capital(broker)
        except Exception as exc:
            _start_failed(f"Could not read the account's equity: {exc}")
        info(f"Account  : ${capital:,.2f} equity (limits are measured from this)")

    recorder = None
    standby_lease = None
    if standby and (no_db or (broker_name == "paper" and not paper_book)):
        error("--standby needs a database and a stable book: a real broker or --paper-book.")
        return
    if paper_book and (no_db or broker_name != "paper"):
        warn("--paper-book only works with the paper broker and a database; ignoring it.")
        paper_book = None
    if not no_db:
        from trading_ai.storage import TradeRecorder, TradingStore, restore_paper_account
        book = None
        if broker_name != "paper":
            try:
                book = f"{broker_name}:{broker.get_account().account_id}"
            except Exception as exc:
                _start_failed(f"Could not read the account: {exc}")
        elif paper_book:
            book = f"paper:{paper_book}"
        try:
            store = TradingStore(db_url)
            if standby and book is not None:
                # Wait BEFORE restoring state or writing a run row: a paper
                # book restored now would be hours stale at takeover.
                from trading_ai.runtime.lease import EngineLease as _Lease
                from trading_ai.runtime.standby import Standby
                standby_lease = _Lease(store.engine, book)
                info(f"Standby  : waiting to take over book {book} (Ctrl+C to stop)")
                Standby(standby_lease, notify=_standby_alert).wait()
            if paper_book and book is not None:
                if restore_paper_account(store, book, broker):
                    info(f"Paper    : continuing saved account '{paper_book}'")
                else:
                    info(f"Paper    : new saved account '{paper_book}' "
                         f"with ${capital:,.0f}")
            recorder = TradeRecorder(store, broker_name=broker_name,
                                     mode="paper" if paper_mode else "live", book=book)
            recorder.start(symbol_list, capital, event_bus)
            info(f"History  : saving to {store.dialect} database (run {recorder.run_id[:8]})")
        except Exception as exc:
            # Never trade without it: the lease, saved pause and stops, reconciliation
            # and phone limits all live there. --no-db is the deliberate way to do that.
            if standby_lease is not None:
                standby_lease.release()
            _database_unusable(exc)

    # Smart execution (TRADING_EXEC_MODE=smart; default off): marketable limits
    # with a timeout, TWAP for large orders, TCA per fill. Wraps the broker, so
    # the engine, recorder and reconciler all see one parent order per decision.
    from trading_ai.execution import ExecutionConfig, SmartExecutionBroker, TcaStore
    smart = None
    tca_store = None
    try:
        exec_cfg = ExecutionConfig.from_env()
        if exec_cfg.enabled:
            if recorder is not None:
                tca_store = TcaStore(engine=recorder.store.engine, book=recorder.book)
            smart = SmartExecutionBroker(broker_instance, exec_cfg, tca=tca_store)
            broker = smart
            info("Execution: smart orders (marketable limits, TWAP, TCA)")
    except Exception as exc:
        warn(f"Smart execution disabled ({exc}); orders go straight to the broker.")
        smart, tca_store, broker = None, None, broker_instance
    if smart is None and recorder is not None:
        # Orders go straight to the broker: still keep what each was expected to cost.
        try:
            from trading_ai.execution.cost_log import CostLog
            from trading_ai.execution.quotes import default_quotes
            tca_store = TcaStore(engine=recorder.store.engine, book=recorder.book)
            recorder.observers.append(CostLog(tca_store, default_quotes(broker_instance)).observe)
        except Exception as exc:
            warn(f"Trading-cost log disabled: {exc}")

    # Strategies come from config/strategies.yaml (TRADING_AI_STRATEGIES_FILE).
    # The shipped file runs the composite generator live at 0.15, exactly as
    # before; the MA-cross and RSI baselines run in shadow (logged only).
    from trading_ai.strategies.registry import DEFAULT_CONFIG_PATH, default_registry
    from trading_ai.strategies.router import build_routers
    strategies_path = os.environ.get("TRADING_AI_STRATEGIES_FILE") or DEFAULT_CONFIG_PATH
    generators: dict[str, Any]
    governance = None
    shadow = None
    try:
        reg = default_registry()
        specs = list(reg.load(strategies_path))
        shadow = _shadow_recorder(reg, specs, recorder)
        # Promotion gates: each strategy runs at the stage governance gives it
        # (research = off, shadow, paper, live-small, live-full). Nothing is ever
        # seeded into a live stage; a step up needs the gate plus a phone approval.
        if recorder is not None:
            governance = _governance(recorder, specs, capital)
            if governance is not None:
                specs = _governed_specs(governance, specs)
        generators = dict(build_routers(reg, specs, symbol_list,
                                        account_mode="paper" if paper_mode else "live"))
        info(f"Strategy : {strategies_path}")
        _load_champion_models(generators)
    except Exception as exc:
        warn(f"Strategies file unusable ({exc}); using the built-in composite signal.")
        generators = {
            sym: SignalGenerator(sym, config=GeneratorConfig(min_composite_score=0.15))
            for sym in symbol_list
        }

    engine = DecisionEngine(
        broker=broker,
        signal_generators=generators,
        risk_params=RiskParameters(),
        max_etf_position_pct=(float(os.environ["TRADING_MAX_ETF_POSITION_PCT"])
                              if os.environ.get("TRADING_MAX_ETF_POSITION_PCT") else None),
        event_bus=event_bus,
        config=EngineConfig(
            paper_mode=paper_mode,
            trading_enabled=trade,
            allow_short=allow_short,
            primary_timeframe=tf,
        ),
        initial_capital=capital,
        limits=TradingLimits.from_env(),
        exits=ExitManager(ExitConfig.from_env()),
        portfolio_overlay=_portfolio_overlay(),
    )

    lease = None
    explanations = None
    if recorder is not None:
        # One engine per book: a second copy on the same account exits (75)
        # instead of double-trading. systemd: RestartPreventExitStatus=75.
        from trading_ai.runtime.lease import EXIT_LEASE_HELD, EngineLease, LeaseHeldError
        try:
            lease = standby_lease or EngineLease(recorder.store.engine, recorder.book)
            try:
                lease.acquire()   # no-op when the standby already holds it
            except LeaseHeldError as exc:
                error(str(exc))
                recorder.stop(broker)
                raise SystemExit(EXIT_LEASE_HELD) from None
            lease.start_heartbeat(on_lost=lambda why: engine.pause(f"engine lease lost: {why}"))
            # Durable activity history (before alerts, so reloaded events aren't re-pushed).
            from trading_ai.storage.events import EventStore
            engine.activity.attach_store(EventStore(recorder.store.engine, recorder.book))
            # A plain-English "why" for every order (phone "Why?" screen).
            from trading_ai.storage.explanations import ExplanationStore
            explanations = ExplanationStore(recorder.store.engine, book=recorder.book)
            engine.attach_explanations(explanations)

            from trading_ai.engine.reconciliation import Reconciler
            reconciler = Reconciler(
                broker,
                expected=recorder.expected_positions,
                adopt_order=recorder.record_order,
                known_order=recorder.knows_order,
                on_mismatch=lambda reason: engine.pause(reason),
            )
            recorder.sync(broker)   # first record what filled while off (stops at the broker)
            startup = reconciler.startup()
            if not startup.ok:
                warn("Positions differ from recorded history (accepted as starting point):")
                for issue in startup.issues():
                    console.print(f"    [muted]{issue}[/muted]")
            engine.attach_reconciler(reconciler)
            from trading_ai.storage.exits import ExitStore
            engine.exits.attach_store(ExitStore(recorder.store.engine, recorder.book))
            from trading_ai.storage.engine_state import EngineStateStore
            engine.attach_state_store(EngineStateStore(recorder.store.engine, recorder.book))
            engine.restore_income(recorder.interest_earned())
        except Exception as exc:
            if lease is not None:
                lease.release()
            _database_unusable(exc)
        if engine.is_paused:
            warn(f"Engine starts PAUSED ({engine.pause_reason}). Resume from the phone "
                 "or API when you're ready.")

    # Bounded strategy controls: the phone may tighten the .env limits at once
    # and loosen them back (never above .env) only after a delay.
    bounded = None
    if recorder is not None:
        from trading_ai.controls import BoundedLimits, ControlsError, LimitOverrideStore
        from trading_ai.controls.bounded import apply_to_engine, loosen_delay_from_env
        from trading_ai.storage.audit import AuditLog
        try:
            limit_store = LimitOverrideStore(recorder.store.engine)
            limit_store.create_tables()
            bounded = BoundedLimits(
                TradingLimits.from_env(), store=limit_store,
                audit=AuditLog(recorder.store.engine),
                on_change=apply_to_engine(engine), loosen_delay=loosen_delay_from_env())
            bounded.start()
        except ControlsError as exc:
            warn(f"Phone limit controls disabled: {exc}")
            bounded = None
        except Exception as exc:     # tighter limits set on the phone would be lost
            if lease is not None:
                lease.release()
            _database_unusable(exc)
        with contextlib.suppress(OSError):       # it works: a new fault alerts at once
            DATABASE_ALERT_MARK.unlink(missing_ok=True)

    # Deposits / withdrawals. Paper: simulated, only for a named --paper-book
    # (an unnamed paper run is thrown away on exit). Real broker: manual —
    # confirmed here, completed by you on the broker's website.
    funding_service = None
    if recorder is not None and (broker_name != "paper" or paper_book):
        from trading_ai.funding import (
            FundingLimits,
            FundingService,
            FundingStore,
            ManualProvider,
            SimulatedProvider,
        )
        # NB: not `provider` — that name is the market-data provider used below.
        funding_provider = (SimulatedProvider(broker) if broker_name == "paper"
                            else ManualProvider())
        try:
            funding_service = FundingService(
                FundingStore(recorder.store.engine, book=recorder.book), funding_provider,
                available_cash=lambda: broker.get_account().cash,
                limits=FundingLimits.from_env(),
                on_flow=lambda amount, t: engine.record_cash_flow(amount, t.transfer_id),
            )
            info(f"Funding  : {funding_provider.name} transfers")
        except Exception as exc:
            warn(f"Funding disabled: {exc}")

    # Push alerts to the phone via ntfy (TRADING_NOTIFY_NTFY_TOPIC enables it).
    from trading_ai.notify.subscriber import (
        attach_funding_notifier,
        attach_notifier,
        notifier_from_env,
    )
    try:
        notifier = notifier_from_env()
    except Exception as exc:
        warn(f"Phone alerts disabled: {exc}")
        notifier = None

    # Paired phones (QR) and their real-time push subscriptions (Web Push,
    # no Firebase). Push is on once a phone registers; TRADING_PUSH_DISABLED=1 stops it.
    devices = None
    push_store = None
    webpush = None
    if recorder is not None:
        from trading_ai.api.devices import DeviceRegistry
        devices = DeviceRegistry(recorder.store.engine)
        try:
            from trading_ai.notify.background import BackgroundNotifier
            from trading_ai.notify.webpush import PushStore, WebPushNotifier, combine
            push_store = PushStore(recorder.store.engine)
            push_store.create_tables()
            registry = devices
            webpush = WebPushNotifier.from_env(
                push_store,
                is_active=lambda d: (x := registry.get(d)) is not None and x.active)
            notifier = combine(notifier, BackgroundNotifier(webpush, name="webpush")
                               if webpush else None)
        except Exception as exc:
            warn(f"Phone push disabled: {exc}")
    if notifier is not None:
        attach_notifier(engine, notifier)
        if funding_service is not None:
            attach_funding_notifier(funding_service, notifier)
        info("Alerts   : ntfy push notifications on")

    # Manual transfers on a real Alpaca account settle themselves once the
    # broker shows the cash (checked about every 10 minutes).
    matcher = None
    if funding_service is not None and broker_name == "alpaca":
        from trading_ai.funding.matcher import (
            ActivityMatcher,
            AlpacaCashActivities,
            MatcherSettings,
        )
        try:
            matcher = ActivityMatcher(funding_service, AlpacaCashActivities.from_env(),
                                      settings=MatcherSettings.from_env(), notifier=notifier)
            info("Funding  : auto-settling manual transfers from Alpaca cash activity")
        except Exception as exc:
            warn(f"Transfer auto-settle disabled: {exc}")

    if with_dashboard:
        import threading

        from trading_ai.core.safety import check_dashboard_bind, resolve_dashboard_host
        from trading_ai.dashboard.app import run_dashboard
        dash_host = resolve_dashboard_host()
        try:
            check_dashboard_bind(dash_host)
        except ValueError as exc:
            error(f"Dashboard not started: {exc}")      # trading carries on without it
        else:
            threading.Thread(
                target=run_dashboard,
                kwargs={"engine": engine, "broker": broker, "host": dash_host,
                        "port": 8050, "debug": False},
                daemon=True,
            ).start()
            success("Dashboard → [highlight]http://localhost:8050[/highlight]")

    if with_api:
        from trading_ai.api.config import ApiConfigError, ApiSettings
        from trading_ai.api.server import start_api_thread
        try:
            api_settings = ApiSettings.from_env(host=api_host, port=api_port)
        except ApiConfigError as exc:
            error(f"Phone API not started: {exc}")
            if lease is not None:
                lease.release()
            return
        trade_source = None
        history = None
        accounts_api = None
        if recorder is not None:
            from trading_ai.api.history import HistorySource
            from trading_ai.storage import StoredTradeSource
            # Unnamed paper runs each get their own book; show the phone all
            # of their trades. Equity always follows the current account.
            shared = broker_name == "paper" and not paper_book
            trade_source = StoredTradeSource(
                recorder.store, book=None if shared else recorder.book)
            history = HistorySource(recorder.store, book=recorder.book)
            if funding_service is not None:
                history.flows = funding_service.flows
            # Every account in this database side by side (GET /accounts, ?book=).
            from trading_ai.api.accounts import AccountsApi
            from trading_ai.storage.accounts import AccountsReader
            accounts_api = AccountsApi(
                AccountsReader(recorder.store,
                               funding_engine=recorder.store.engine if funding_service else None),
                history)
        audit_log = None
        if recorder is not None:
            from trading_ai.storage.audit import AuditLog
            audit_log = AuditLog(recorder.store.engine)
        from trading_ai.api.devices import warn_legacy_tokens
        warn_legacy_tokens(api_settings)
        start_api_thread(engine, api_settings, trade_source, history, funding_service, audit_log,
                         devices=devices, notifier=notifier, explanations=explanations,
                         push=(push_store, webpush) if push_store is not None else None,
                         reports=(recorder.store.engine, recorder.book) if recorder else None,
                         controls=bounded, accounts=accounts_api,
                         governance=(governance, recorder.store.engine, recorder.book)
                         if governance is not None and recorder is not None else None,
                         tca=tca_store)
        success(f"Phone API → [highlight]http://{api_settings.host}:{api_settings.port}/api/v1[/highlight]  "
                f"[muted](controls {'on' if api_settings.control_token else 'off'})[/muted]")
        if api_settings.host in ("127.0.0.1", "localhost", "::1"):
            tip(f"Expose it to your phone over HTTPS with: "
                f"[highlight]tailscale serve --bg {api_settings.port}[/highlight]")

    # Market-aware scheduler: equities cycle in exchange hours (a little
    # after each bar closes; daily bars 10 min before the close), crypto 24/7.
    from trading_ai.runtime.service import CycleReport, ServiceConfig, TradingService

    def _print_cycle(report: CycleReport) -> None:
        section(f"Bar update  {report.started_at:%H:%M:%S} UTC")
        for r in report.results:
            sig = r.signal
            if sig is not None:
                up = sig.direction.value == "long"
                c = "green" if up else "red"
                console.print(
                    f"  [{c}]{'↑' if up else '↓'}[/{c}] [accent]{r.symbol}[/accent]  "
                    f"{sig.direction.value.upper():5s}  conf=[accent]{sig.confidence:.0%}[/accent]  "
                    f"[muted]{sig.regime.value}[/muted]")
            elif r.status == "no signal":
                console.print(f"  [muted]→ {r.symbol}  no signal[/muted]")
            else:
                warn(f"{r.symbol}: {r.status}{f' ({r.detail})' if r.detail else ''}")
        for sym in report.exits:
            warn(f"{sym}: protective exit triggered, position closed")
        if report.breaker:
            warn(f"Circuit breaker tripped, trading paused: {report.breaker}")
        acct = broker.get_account()
        pnl = acct.equity - capital
        pnl_c = "green" if pnl >= 0 else "red"
        positions = broker.get_positions()
        console.print(f"\n  Equity: [accent]${acct.equity:,.2f}[/accent]  "
                      f"P&L: [{pnl_c}]{pnl:+,.2f}[/{pnl_c}]  Positions: {len(positions)}\n")
        for pos in positions:
            console.print(
                f"    {pos.symbol:6s}  {pos.side.value.upper():4s}  qty={pos.quantity:.4f}  "
                f"avg={pos.avg_entry_price:.2f}  last={pos.last_price or 0:.2f}  "
                f"unrealised={pos.unrealised_pnl:+.2f}")

    if smart is not None:
        _lease = lease
        smart.halted = lambda: (engine.is_paused or engine.risk_halted
                                or (_lease is not None and not _lease.held))
        smart.start()

    accruals: list = []
    if isinstance(broker_instance, PaperBroker) and provider.name != "synthetic":
        from trading_ai.portfolio.accruals import paper_accruals
        def _income(source: str, amount: float) -> None:
            if source == "interest":
                engine.record_income(amount)
            if recorder is not None:
                recorder.record_income(source, amount)

        accruals = paper_accruals(broker_instance, provider, on_income=_income,
                                  book=paper_book, persist=recorder is not None and bool(paper_book))

    adjustments: list = []
    if provider.name != "synthetic":
        from trading_ai.portfolio.dividends import DividendStops, yfinance_dividends
        from trading_ai.portfolio.splits import SplitAdjuster, yfinance_splits
        def _split_alert(message: str, sym: str, urgent: bool) -> None:
            # "data_outage" with a symbol is the urgent "stop-loss not being checked".
            engine.activity.record("data_outage" if urgent else "split", message,
                                   level="critical" if urgent else "warning", symbol=sym)

        adjustments = [SplitAdjuster(broker_instance, engine.exits, recorder,
                                     yfinance_splits, alert=_split_alert),
                       DividendStops(broker_instance, engine.exits, recorder,
                                     yfinance_dividends, alert=_split_alert)]

    def _on_cycle(report: CycleReport) -> None:
        if governance is not None:
            _apply_governance(governance, generators)
        _print_cycle(report)

    sleeve = None
    if isinstance(broker_instance, PaperBroker):
        from loguru import logger

        from trading_ai.portfolio.sleeve import Sleeve, config_from_env
        sleeve_config = config_from_env()
        if sleeve_config is not None and not engine.exits.config.check_seconds:
            logger.error("Sleeve not started: its stops need TRADING_EXIT_CHECK_SECONDS above 0")
        elif sleeve_config is not None:
            state = (Path("data") / f"sleeve_{paper_book}.json"
                     if recorder is not None and paper_book else None)
            sleeve = Sleeve(engine, sleeve_config, state)

    from trading_ai.portfolio import fund_signal
    if fund_signal.enabled():
        accruals = [*accruals, fund_signal.FundSignal(
            notifier, Path("data") / "fund_signals.jsonl").tick]

    from trading_ai.data.backup_feed import with_backup

    provider = with_backup(provider, engine.activity.record)
    service = TradingService(
        engine, provider, config=ServiceConfig(timeframe=tf), symbols=symbol_list,
        recorder=recorder, funding=funding_service, matcher=matcher, lease=lease,
        on_cycle=_on_cycle, shadow=shadow, accruals=accruals, adjustments=adjustments,
        sleeve=sleeve,
    )

    success("Engine running  [muted](Ctrl+C to stop)[/muted]\n")

    import signal as _signal

    def _graceful(signum: int, _frame: object) -> None:
        raise KeyboardInterrupt  # same clean path as Ctrl+C

    with contextlib.suppress(ValueError):  # not in the main thread (e.g. tests)
        _signal.signal(_signal.SIGTERM, _graceful)

    try:
        service.run_forever()
    except KeyboardInterrupt:
        # Ctrl+C, or SIGTERM from systemd/Docker. Stopping the service must
        # never liquidate the book: positions stay open and keep their saved
        # stop/target levels for the next start. Flatten explicitly with the
        # kill switch, or opt in with --flatten-on-exit.
        console.print()
        warn("Stopping engine …")
        if not flatten_on_exit:
            info("Open positions are kept (use the kill switch to close everything).")
        if smart is not None:
            smart.stop()   # cancel working child orders; flattening still goes out at market
        service.close(flatten=flatten_on_exit)
        if bounded is not None:
            bounded.stop()
        broker.print_summary()
        success("Stopped cleanly.")


def _shadow_recorder(reg: Any, specs: list[Any], recorder: Any) -> Any:
    """Champion/challenger in shadow for TRADING_SHADOW_CHALLENGERS (strategies.yaml ids)."""
    wanted = [x.strip() for x in os.environ.get("TRADING_SHADOW_CHALLENGERS", "").split(",")
              if x.strip()]
    if not wanted or recorder is None:
        return None
    from trading_ai.mlops.shadow import ShadowRecorder
    from trading_ai.strategies.adapter import StrategySignalAdapter
    by_id = {s.id: s for s in specs}
    missing = [w for w in wanted if w not in by_id]
    if missing:
        warn(f"Shadow challengers not in strategies.yaml, ignored: {', '.join(missing)}")
    def factory(spec: Any) -> Callable[[str], Any]:
        return lambda sym: StrategySignalAdapter(reg.build(spec, sym), sym)

    challengers = {sid: factory(by_id[sid]) for sid in wanted if sid in by_id}
    if not challengers:
        return None
    try:
        rec = ShadowRecorder(challengers, engine=recorder.store.engine)
    except Exception as exc:
        warn(f"Shadow challengers disabled: {exc}")
        return None
    info(f"Shadow   : challengers {', '.join(challengers)} (logged only, never traded)")
    return rec


def _governance_alert(title: str, message: str) -> None:
    """Phone alert (ntfy, if configured) for promotions, demotions and requests."""
    from trading_ai.notify.base import Alert
    from trading_ai.notify.ntfy import NtfyNotifier
    ntfy = NtfyNotifier.from_env()
    if ntfy is not None:
        ntfy.send(Alert(title=title, message=message, priority="high",
                        tags=("chart_with_upwards_trend",), kind="governance"))


def _governance(recorder: Any, specs: list[Any], capital: float) -> Any:
    """GovernanceService for this book, seeded from strategies.yaml (None if unusable)."""
    from trading_ai.governance import (
        FillsRecordSource,
        GovernanceService,
        GovernanceStore,
        load_policy,
    )
    from trading_ai.storage.audit import AuditLog
    try:
        db = recorder.store.engine
        budgets = {s.id: s.capital_budget for s in specs}
        gov_store = GovernanceStore(db)
        gov_store.create_tables()   # fresh databases skip migration v8
        service = GovernanceService(
            gov_store, load_policy(),
            FillsRecordSource(db, recorder.book,
                              capital_for=lambda sid: capital * budgets.get(sid, 1.0)),
            specs={s.id: s for s in specs}, audit=AuditLog(db), notify=_governance_alert)
        added = service.sync()
        if added:
            info(f"Gates    : new strategies start at their first stage: {', '.join(added)}")
        return service
    except Exception as exc:
        warn(f"Promotion gates disabled ({exc}); strategies run as configured.")
        return None


def _governed_specs(governance: Any, specs: list[Any]) -> list[Any]:
    """strategies.yaml specs with the mode and capital budget governance allows."""
    from dataclasses import replace
    out = []
    for spec in specs:
        mode = governance.mode_for(spec.id)
        if mode is None:      # research stage: not run at all
            continue
        out.append(replace(spec, mode=mode,
                           capital_budget=governance.budget_for(spec.id, spec.capital_budget)))
    return out


def _apply_governance(governance: Any, routers: dict[str, Any]) -> None:
    """Once per cycle: auto-demote on breach, then push current stages into the routers."""
    from trading_ai.strategies.base import StrategyMode
    try:
        for d in governance.check_breaches():
            warn(f"{d.strategy_id}: demoted to {d.to_stage.value} ({d.reason})")
        governance.expire_requests()
        for router in routers.values():
            set_mode = getattr(router, "set_mode", None)
            if set_mode is None:
                continue
            for sid in router.strategy_ids:
                # Research (None) can't be removed from a running router: shadow never trades.
                set_mode(sid, governance.mode_for(sid) or StrategyMode.SHADOW)
    except Exception as exc:  # gates must never stop the trading loop
        warn(f"Promotion gates check failed: {exc}")


def _start_failed(message: str) -> NoReturn:
    """
    Give up on starting: say why on screen and in the log file (the appliance
    keeps only the log), and exit non-zero so whatever started us knows.
    """
    from loguru import logger

    error(message)
    logger.error(message)
    sys.exit(1)


DATABASE_ALERT_MARK = Path("data") / "database-alert-sent"
DATABASE_ALERT_EVERY = 6 * 3600.0     # seconds; a supervisor retries every few minutes


def _database_unusable(exc: Exception) -> NoReturn:
    """Refuse to start without the trading database, and tell the phone (ntfy)."""
    import time

    from trading_ai.notify.base import Alert
    from trading_ai.notify.ntfy import NtfyNotifier
    from trading_ai.storage import DatabaseDamagedError

    what = "is damaged or missing" if isinstance(exc, DatabaseDamagedError) else "can't be used"
    try:
        due = time.time() - DATABASE_ALERT_MARK.stat().st_mtime >= DATABASE_ALERT_EVERY
    except OSError:
        due = True
    ntfy = NtfyNotifier.from_env() if due else None
    # No details in the push: the error can name folders, hosts and users.
    if ntfy is not None and ntfy.send(Alert(
            title="Trading stopped: database problem",
            message=f"The trading database {what}, so the engine did not start. Nothing is "
                    "trading and the engine is not watching stops. The log has the details.",
            priority="urgent", tags=("rotating_light",), kind="error")):
        with contextlib.suppress(OSError):
            DATABASE_ALERT_MARK.parent.mkdir(parents=True, exist_ok=True)
            DATABASE_ALERT_MARK.touch()
    _start_failed(f"Not trading: the trading database {what}: {exc}\n"
                  "The file was not replaced. See \"The database is damaged\" in "
                  "docs/runbook.md.")


def _account_capital(broker: Any) -> float:
    """
    A real broker's equity, not ``--capital``, is what drawdown is measured
    from: a $1,000 account against the $100,000 default reads as down 99%.
    """
    equity = float(broker.get_account().equity)
    if not equity > 0:
        raise ValueError(f"account equity is {equity}")
    return equity


def _portfolio_overlay() -> Any:
    """Portfolio-level limits from TRADING_PORTFOLIO_* (None when disabled)."""
    from trading_ai.portfolio.overlay import PortfolioRiskOverlay
    try:
        overlay = PortfolioRiskOverlay.from_env()
    except Exception as exc:
        warn(f"Portfolio limits disabled: {exc}")
        return None
    if overlay is not None:
        info("Risk     : portfolio limits on (weights, sectors, correlation, volatility)")
    return overlay


def _load_champion_models(routers: dict[str, Any]) -> None:
    """Give each symbol's composite strategy its registered champion model, if any."""
    from trading_ai.models.registry import load_champion_ensemble
    from trading_ai.strategies.composite import CompositeSignalStrategy
    for sym, router in routers.items():
        try:
            ens = load_champion_ensemble(sym)
        except Exception as exc:
            warn(f"Model    : could not load champion for {sym} ({exc}); running without ML")
            continue
        if ens is None:
            continue
        for sid in router.strategy_ids:
            strat = router.strategy(sid)
            if isinstance(strat, CompositeSignalStrategy):
                strat.generator.set_ensemble(ens)
                info(f"Model    : {sym} uses its champion model ({sid})")


# ══════════════════════════════════════════════════════════════
#  HISTORY
# ══════════════════════════════════════════════════════════════

@cli.command()
@click.option("--db", "db_url", default=None, envvar="TRADING_AI_DATABASE_URL",
              help="Database URL [default: sqlite:///data/trading.db]")
@click.option("--limit", default=20, show_default=True, help="Rows to show")
@click.option("--symbol", default=None, help="Only trades for this symbol")
def history(db_url: str | None, limit: int, symbol: str | None) -> None:
    """
    📒 Show saved trades, open positions and the latest balance.

    \b
    Examples:
      trading-ai history
      trading-ai history --symbol AAPL --limit 50
    """
    from rich.table import Table

    from trading_ai.storage import TradingStore

    store = TradingStore(db_url)
    print_banner("Trade History")

    bal = store.latest_balance()
    if bal:
        info(f"Latest balance ({bal['timestamp']:%Y-%m-%d %H:%M} UTC, {bal['broker']}): "
             f"cash ${bal['cash']:,.2f}  equity ${bal['equity']:,.2f}")
    summary = store.trade_summary()
    info(f"Closed trades: {summary['trades']}  win rate {summary['win_rate']:.0%}  "
         f"realised P&L ${summary['realised_pnl']:+,.2f}")

    positions = store.current_positions()
    if positions:
        table = Table(title="Open positions")
        for col in ("Book", "Symbol", "Side", "Qty", "Avg entry", "Last", "Unrealised"):
            table.add_column(col)
        for p in positions:
            table.add_row(p["book"], p["symbol"], p["side"], f"{p['quantity']:g}",
                          f"{p['avg_entry_price']:.2f}", f"{p['last_price'] or 0:.2f}",
                          f"{p['unrealised_pnl'] or 0:+.2f}")
        console.print(table)

    trades = store.recent_trades(limit=limit, symbol=symbol)
    if not trades:
        tip("No closed trades saved yet. Run `trading-ai run` to start recording.")
        return
    table = Table(title=f"Last {len(trades)} closed trades")
    for col in ("Exit (UTC)", "Symbol", "Side", "Qty", "Entry", "Exit", "Net P&L"):
        table.add_column(col)
    for tr in trades:
        colour = "green" if tr["net_pnl"] >= 0 else "red"
        table.add_row(f"{tr['exit_time']:%Y-%m-%d %H:%M}", tr["symbol"],
                      "long" if tr["side"] == "buy" else "short", f"{tr['quantity']:g}",
                      f"{tr['entry_price']:.2f}", f"{tr['exit_price']:.2f}",
                      f"[{colour}]{tr['net_pnl']:+,.2f}[/{colour}]")
    console.print(table)


# ══════════════════════════════════════════════════════════════
#  DASHBOARD
# ══════════════════════════════════════════════════════════════

@cli.command()
@click.option("--host",  default=None,
              help="Address on this machine to listen on (default: $DASHBOARD_HOST or 127.0.0.1)")
@click.option("--port",  default=8050, show_default=True, help="Port to listen on")
@click.option("--debug", is_flag=True, default=False,     help="Enable Dash debug mode")
@click.option("--db-url", default=None,
              help="Database to read trades/balances from (default: $TRADING_AI_DATABASE_URL "
                   "or data/trading.db)")
@click.option("--book", default=None,
              help="Book to show, e.g. alpaca:<account> or paper:NAME "
                   "(default: $TRADING_DASHBOARD_BOOK or the latest run's book)")
def dashboard(host: str | None, port: int, debug: bool,
              db_url: str | None, book: str | None) -> None:
    """
    🌐 Launch the private web dashboard (password login, reads the database).

    \b
    Opens a Plotly Dash web dashboard at http://localhost:<port>.
    Perfect for reviewing backtest results or monitoring a running engine.

    \b
    Examples:
      trading-ai dashboard
      trading-ai dashboard --port 8080
    """
    from trading_ai.core.safety import check_dashboard_bind, resolve_dashboard_host
    host = resolve_dashboard_host(host)
    try:
        check_dashboard_bind(host)
    except ValueError as exc:
        error(str(exc))
        sys.exit(1)
    from trading_ai.dashboard.app import run_dashboard
    success(f"Dashboard → [highlight]http://localhost:{port}[/highlight]  [muted](Ctrl+C to stop)[/muted]")
    run_dashboard(host=host, port=port, debug=debug, db_url=db_url, book=book)


# ══════════════════════════════════════════════════════════════
#  MOBILE TOKEN
# ══════════════════════════════════════════════════════════════

@cli.command("mobile-token")
@click.option("--control", is_flag=True, default=False,
              help="Generate a pause/resume/kill control token instead of a read token")
@click.option("--funding", is_flag=True, default=False,
              help="Generate a deposit/withdraw funding token instead of a read token")
def mobile_token(control: bool, funding: bool) -> None:
    """
    🔑 Generate a random token for the private phone API.

    \b
    Put it in .env, restart the engine, and enter it in the phone app.
    To revoke a token, replace it in .env and restart.

    \b
    Examples:
      trading-ai mobile-token            # read-only token for the app
      trading-ai mobile-token --control  # separate token for pause/resume/kill
      trading-ai mobile-token --funding  # separate token for deposits/withdrawals
    """
    from trading_ai.api.config import (
        CONTROL_TOKEN_ENV_VAR,
        FUNDING_TOKEN_ENV_VAR,
        TOKEN_ENV_VAR,
        generate_token,
    )
    if control and funding:
        error("Pick one of --control or --funding.")
        raise SystemExit(2)
    var = CONTROL_TOKEN_ENV_VAR if control else FUNDING_TOKEN_ENV_VAR if funding else TOKEN_ENV_VAR
    console.print(f"{var}={generate_token()}")


# ══════════════════════════════════════════════════════════════
#  Module entry point
# ══════════════════════════════════════════════════════════════

# ── Funding admin (bank accounts, manual settlement, audit) ──
from trading_ai.cli.funding import funding as _funding_group  # noqa: E402

cli.add_command(_funding_group)

from trading_ai.cli.audit import audit as _audit_group  # noqa: E402

cli.add_command(_audit_group)

from trading_ai.cli.pairing import devices as _devices_cmd  # noqa: E402
from trading_ai.cli.pairing import pair as _pair_cmd  # noqa: E402

cli.add_command(_pair_cmd)
cli.add_command(_devices_cmd)

from trading_ai.cli.reports import export as _export_cmd  # noqa: E402
from trading_ai.cli.reports import gains as _gains_cmd  # noqa: E402
from trading_ai.cli.reports import retention as _retention_group  # noqa: E402
from trading_ai.cli.reports import statement as _statement_cmd  # noqa: E402

for _cmd in (_statement_cmd, _gains_cmd, _export_cmd, _retention_group):
    cli.add_command(_cmd)

from trading_ai.cli.db import db as _db_group  # noqa: E402

cli.add_command(_db_group)

from trading_ai.cli.config_cmd import config as _config_group  # noqa: E402

cli.add_command(_config_group)



@cli.command("rotate-token")
@click.argument("var", type=click.Choice(["TRADING_API_TOKEN", "TRADING_API_CONTROL_TOKEN",
                                          "TRADING_API_FUNDING_TOKEN"]))
@click.option("--env-file", default=".env", show_default=True, type=click.Path(dir_okay=False))
def rotate_token_cmd(var: str, env_file: str) -> None:
    """
    🔄 Replace a phone API token in .env with a new random one (printed once).

    Restart the engine, then enter the new token in the phone app. The old
    token stops working at the restart.
    """
    from trading_ai.api.security import rotate_token
    token = rotate_token(env_file, var)
    console.print(f"{var}={token}")
    warn("Shown once. Restart the engine and update the phone app.")

if __name__ == "__main__":
    cli()
