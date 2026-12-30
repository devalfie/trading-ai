# Trading AI

**A research platform for designing, back-testing and paper-trading algorithmic trading strategies in Python, with risk management built in from the start.**

> Educational and research use only. Nothing here is financial advice. Back-test thoroughly and paper trade first; never risk money you can't afford to lose.

## What's inside

```text
market data (yfinance / Alpaca)
      │
      ▼
indicators ─ trend, momentum, volatility, volume, Fibonacci
price action ─ support/resistance, breakouts, market structure
market regime ─ trending / ranging / high or low volatility
      │
      ▼
decision engine ─ adaptive signal weighting + plain-English explanation of each decision
                  (+ an XGBoost model, only for symbols where a trained one was promoted)
      │
      ▼
risk manager ─ position sizing (Kelly, ATR, fixed-fraction), daily/weekly loss limits,
               drawdown circuit breaker, exposure and correlation caps
      │
      ▼
broker ─ built-in paper broker or Alpaca paper account      ─▶  Dash dashboard
```

The package also holds research code that the running engine does not use: news sentiment,
multi-timeframe scoring, and the LSTM and PPO models. None has been shown to improve the
engine (see [docs/research-log.md](docs/research-log.md)), so none has a vote in its trades.

## Highlights

- **No look-ahead back-testing.** The back-tester steps bar by bar, models commission and slippage, and fills stop-loss and take-profit orders against each bar's high and low.
- **Robustness checks.** Walk-forward validation and Monte Carlo resampling of trade sequences show how fragile a result is, not just its best case.
- **Performance metrics:** Sharpe, Sortino, Calmar, CAGR, max drawdown, win rate, profit factor and more, exported as an HTML report and a trade log CSV.
- **Explainability.** Every signal comes with the factors that drove it, so a decision can be audited instead of trusted blindly.
- **Risk first.** The risk manager can veto any trade, and an emergency stop flattens all positions.
- **Engineering:** typed configuration with Pydantic settings, `loguru` logging, a Click CLI, a Docker image, and GitHub Actions CI.

## Quick start

Requires Python 3.11–3.13.

```bash
git clone https://github.com/devalfie/trading-ai.git
cd trading-ai
python -m pip install -e .            # core
python -m pip install -e ".[all]"     # optional: PyTorch, RL, Alpaca, sentiment

trading-ai demo                       # guided walkthrough on real market data
trading-ai analyse AAPL --days 365    # indicators, regime and model signal for one symbol
trading-ai backtest --symbol AAPL --start 2021-01-01 --capital 100000
trading-ai dashboard                  # http://localhost:8050
```

No API keys are needed for analysis and back-testing. For paper trading through Alpaca, copy `.env.example` to `.env`, add paper-account keys, then:

```bash
trading-ai setup                                  # interactive configuration
trading-ai run --symbols AAPL,MSFT --paper
```

**To run it on a Windows laptop with practice money**, follow [docs/getting-started.md](docs/getting-started.md).
For development, `START.bat` (`start.sh` on macOS and Linux) installs the package and runs the demo.

## Trade history database

`trading-ai run` saves every order, fill, closed trade, open position and a balance snapshot (cash and equity) on each cycle, so history survives restarts.

- Default: a local SQLite file at `data/trading.db` (git-ignored, nothing to install).
- PostgreSQL: `pip install -e ".[postgres]"`, then set `TRADING_AI_DATABASE_URL=postgresql+psycopg://user:pass@host/trading_ai` or pass `--db`.
- Turn it off with `trading-ai run --no-db`.
- The engine does not start if this database is damaged or cannot be used; see `docs/runbook.md`.
- View it with `trading-ai history` (latest balance, open positions, recent trades).

Closed trades are paired from fills with the average-cost method. Paper-broker runs start from fresh capital, so each run is its own "book"; a real broker account is one book across runs, so a position opened before a restart still closes into one trade. In code, `trading_ai.storage.TradingStore` reads everything back as plain dicts, and `StoredTradeSource` returns `core.models.Trade` objects.

## Private phone API

`trading-ai run ... --with-api` starts a small, token-protected, read-only API
(plus pause/resume behind a second token) for the Android app, reachable only
over Tailscale. See [docs/private-api.md](docs/private-api.md).

## Deploy

One private machine runs the engine and the phone API around the clock; your
phone reaches it over Tailscale HTTPS, and nothing is exposed to the internet.

```bash
cp .env.example .env && chmod 600 .env   # add the three phone tokens
make deploy-check                        # catches unsafe or broken settings
make deploy-up                           # Docker: engine + nightly backups
sudo tailscale serve --bg 8765           # HTTPS for the phone, tailnet only
```

- Restarts on crashes and reboots; stopping is graceful and leaves positions open.
- Nightly database backups (7 daily + 4 weekly), checksummed and integrity-checked;
  `make backup`, `make backup-verify`, `make restore BACKUP=…`.
- No Docker? `deploy/trading-ai.service` + `deploy/trading-ai-backup.timer` (+ `deploy/trading-ai-research.timer` for the nightly strategy study) for systemd.

Full guide: [docs/deployment.md](docs/deployment.md). What to do when something
happens (circuit breaker, reconciliation, restores, lost phone):
[docs/runbook.md](docs/runbook.md).

## Tests

```bash
python -m pip install -e ".[dev]"
python -m pytest
```

## Project layout

| Path | Purpose |
| --- | --- |
| `src/trading_ai/indicators/` | Technical indicators |
| `src/trading_ai/analysis/` | Price action, market regime, multi-timeframe and statistical analysis |
| `src/trading_ai/models/` | ML models, ensemble, labelling and validation |
| `src/trading_ai/rl/` | Trading environment and PPO agent |
| `src/trading_ai/engine/` | Signal generation, adaptive weights and the decision engine |
| `src/trading_ai/risk/` | Position sizing and the risk manager |
| `src/trading_ai/backtesting/` | Back-tester, metrics and HTML reports |
| `src/trading_ai/brokers/` | Paper broker and Alpaca integration |
| `src/trading_ai/dashboard/` | Dash web dashboard |
| `src/trading_ai/cli/` | Setup wizard, demo and status commands |
| `config/` | Which strategies run (`strategies.yaml`), promotion rules and sector lists. Settings are environment variables: [docs/configuration.md](docs/configuration.md). The hard risk caps are fixed in `src/trading_ai/risk/` |
| `tests/` | pytest suite |

## Limitations

Back-test results depend heavily on data quality, costs and the period tested, and past performance doesn't predict future returns. Live (non-paper) trading is intentionally not the focus of this project.

## Safety defaults

- The dashboard listens on `127.0.0.1` only, refuses any other address, and needs a password. Set `TRADING_DASHBOARD_PASSWORD` (12+ characters); without it, the phone read token is the password, or a one-time password is printed at start-up. To open it from another device, use `tailscale serve`; see [docs/security.md](docs/security.md).
- `trading-ai run --broker alpaca --live` asks you to type `LIVE` before any real-money session starts. For unattended starts, pass `--confirm-live` or set `TRADING_AI_CONFIRM_LIVE=I_UNDERSTAND_REAL_MONEY`. With no terminal and no confirmation, it exits without trading.
- The Docker deployment listens on the host's `127.0.0.1` only (phone access goes through `tailscale serve`).
