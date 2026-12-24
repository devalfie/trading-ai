# Configuration reference

Generated from `src/trading_ai/settings/registry.py` by `trading-ai config docs --write`.
Don't edit by hand: a test fails when this file and the registry differ.

Put values in `.env` (start from `.env.example`, then `chmod 600 .env`) or in the
service environment. Check them with:

```bash
trading-ai config check            # every problem at once, secrets never printed
trading-ai config check --live     # also the rules for real-money trading
trading-ai config show             # effective values, secrets as ***
```

**Secrets from files.** Every variable marked *secret* also accepts `<NAME>_FILE`
pointing at a file that holds the value (Docker secrets, systemd
`LoadCredential=`). The file wins over a plain `<NAME>`. Secret values are
masked as `***` in every log line.


## Application

| Variable | Default | Secret | Meaning |
|---|---|---|---|
| `TRADING_AI_ENV` | `development` |  | development / staging / production. |
| `TRADING_AI_LOG_LEVEL` | `INFO` |  | DEBUG / INFO / WARNING / ERROR. |
| `TRADING_AI_LOG_FILE` | `logs/trading.log` |  | Where the full log goes. |
| `TRADING_AI_LOG_JSON` | `0` |  | 1 = one JSON object per log line (for a log shipper). |
| `TRADING_AI_STRATEGIES_FILE` | `config/strategies.yaml` |  | Which strategies run, live or shadow. |
| `TRADING_AI_BROKER` | `paper` |  | paper / alpaca (deploy/run-engine.sh). |
| `TRADING_AI_MODE` | `paper` |  | paper / live (deploy/run-engine.sh). |
| `TRADING_AI_CONFIRM_LIVE` |  |  | Must be I_UNDERSTAND_REAL_MONEY for an unattended live start. |
| `TRADING_AI_PAPER_BOOK` |  |  | Name of a saved paper account (--paper-book). |
| `TRADING_AI_STANDBY` |  |  | 1 = hot standby: wait for this book's lease, then take over (--standby). |

## Trade history database

| Variable | Default | Secret | Meaning |
|---|---|---|---|
| `TRADING_AI_DATABASE_URL` | `sqlite:///data/trading.db` | yes | SQLAlchemy URL. Postgres: postgresql+psycopg://user:pass@host/db. The password part is masked in logs. |
| `POSTGRES_PASSWORD` |  | yes | Password for the compose postgres profile. |
| `TRADING_FUNDING_BACKFILL_BOOK` |  |  | Only for the schema v6 upgrade: the book that existing deposits/withdrawals belong to when the database has several. |
| `TRADING_AI_BACKUP_DIR` | `data/backups` |  | Where nightly backups go. |
| `TRADING_AI_BACKUP_COPY_DIR` |  |  | Second folder for the newest backup (USB drive or synced folder). |
| `TRADING_AI_DRILL_SCRATCH_URL` |  | yes | Scratch Postgres for the monthly restore drill (trading-ai db drill). |
| `TRADING_AI_V7_BACKUP_DONE` |  |  | Postgres only: set 1 after taking a backup, to allow the schema v7 exact-money upgrade. SQLite files are backed up automatically. |

## Broker and market data

| Variable | Default | Secret | Meaning |
|---|---|---|---|
| `ALPACA_API_KEY` |  | yes | Alpaca key id. |
| `ALPACA_SECRET_KEY` |  | yes | Alpaca secret key. |
| `ALPACA_BASE_URL` | `https://paper-api.alpaca.markets` |  | Paper or live trading endpoint. |
| `ALPACA_DATA_FEED` | `iex` |  | iex (free) / sip (paid). |
| `TRADING_ALPACA_BRACKET_ORDERS` | `0` |  | 1 = send stop/take-profit as Alpaca bracket orders. |
| `TRADING_ALPACA_DAY_STOPS` | `1` |  | 1 = also rest each stop-loss at Alpaca as a day order (survives sleep/crash). |
| `TRADING_AI_DATA_PROVIDER` | `yfinance` |  | yfinance / alpaca / synthetic / csv. |

## Private phone API

| Variable | Default | Secret | Meaning |
|---|---|---|---|
| `TRADING_API_TOKEN` |  | yes | Read token for the phone (trading-ai mobile-token). Empty = phone API off. |
| `TRADING_API_CONTROL_TOKEN` |  | yes | Pause/resume/kill token. Empty = controls off. |
| `TRADING_API_FUNDING_TOKEN` |  | yes | Deposit/withdraw token. Empty = no money movement from the phone. |
| `TRADING_API_HOST` | `127.0.0.1` |  | Bind address: loopback or a Tailscale 100.x IP. |
| `TRADING_API_PORT` | `8765` |  | API port. |
| `TRADING_METRICS_TOKEN` |  | yes | Bearer token for /metrics from off-box scrapers (loopback needs none). |
| `TRADING_API_PUBLIC_URL` |  |  | HTTPS URL the phone pairs with (tailscale serve). |
| `TRADING_API_PIN_SET` |  |  | Certificate pins for pairing (default ISRG X1+X2). |

## API brute-force protection

| Variable | Default | Secret | Meaning |
|---|---|---|---|
| `TRADING_API_LOCKOUT_MAX_FAILURES` | `10` |  | Failed logins before lockout. |
| `TRADING_API_LOCKOUT_WINDOW_SECONDS` | `600` |  | Window for counting failures. |
| `TRADING_API_LOCKOUT_SECONDS` | `900` |  | How long a lockout lasts. |
| `TRADING_API_WRITE_RATE_PER_MINUTE` | `30` |  | Write requests per minute. |
| `TRADING_API_WRITE_BURST` | `10` |  | Write burst size. |
| `TRADING_API_MAX_BODY_BYTES` | `16384` |  | Largest request body. |

## Hard trading limits

| Variable | Default | Secret | Meaning |
|---|---|---|---|
| `TRADING_LIMIT_MAX_ORDER_VALUE` | `25000` |  | Notional of one order. |
| `TRADING_LIMIT_MAX_POSITION_VALUE` | `50000` |  | Notional of one symbol. |
| `TRADING_LIMIT_MAX_GROSS_EXPOSURE` | `1.0` |  | Gross exposure / equity. |
| `TRADING_LIMIT_MAX_ORDERS_PER_MINUTE` | `10` |  | Order rate per minute. |
| `TRADING_LIMIT_MAX_ORDERS_PER_DAY` | `200` |  | Orders per day. |
| `TRADING_LIMIT_PRICE_BAND_PCT` | `0.05` |  | Reject prices this far from last. |
| `TRADING_LIMIT_DAILY_LOSS_LIMIT_PCT` | `0.03` |  | Circuit breaker: daily loss. |
| `TRADING_LIMIT_MAX_DRAWDOWN_PCT` | `0.10` |  | Circuit breaker: drawdown. |
| `TRADING_LIMIT_ALLOWED_SYMBOLS` |  |  | Comma list; empty = any symbol. |
| `TRADING_CONTROLS_LOOSEN_DELAY_MINUTES` | `60` |  | Wait before a limit raised from the phone applies (min 15). |

## Exits

| Variable | Default | Secret | Meaning |
|---|---|---|---|
| `TRADING_EXIT_TRAILING_PCT` |  |  | Trailing stop, 0-1. Empty = off. |
| `TRADING_EXIT_DEFAULT_STOP_PCT` |  |  | Stop for positions without one, 0-1. |
| `TRADING_EXIT_CHECK_SECONDS` | `60` |  | Stop/target checks between bars. 0 = bar closes only; else at least 15. |
| `TRADING_EXIT_EMERGENCY_MULT` | `1` |  | Emergency stop distance as a multiple of the signal's stop, 1-10; the signal's stop then applies at the bar's close. 1 = off. |
| `TRADING_EXIT_INTRADAY_TARGETS` | `false` |  | Also take profits between bars. Off: at the close; stops are checked either way. |

## Order execution quality

| Variable | Default | Secret | Meaning |
|---|---|---|---|
| `TRADING_EXEC_MODE` | `off` |  | off / smart. smart = work engine market orders as marketable limits (TWAP if large). |
| `TRADING_EXEC_LIMIT_OFFSET_BPS` | `2` |  | Limit goes this far past the bid/ask. |
| `TRADING_EXEC_MAX_SLIPPAGE_BPS` | `50` |  | Limit never further than this from the arrival mid. |
| `TRADING_EXEC_LIMIT_TIMEOUT_S` | `20` |  | Cancel an unfilled limit after this many seconds. |
| `TRADING_EXEC_FALLBACK` | `market` |  | market / cancel: what happens to the unfilled rest after the timeout. |
| `TRADING_EXEC_TWAP_MIN_NOTIONAL` | `25000` |  | Orders at least this big (USD) are split into TWAP slices. |
| `TRADING_EXEC_TWAP_SLICES` | `5` |  | Number of TWAP slices. |
| `TRADING_EXEC_TWAP_INTERVAL_S` | `60` |  | Seconds between TWAP slices. |
| `TRADING_EXEC_HALF_SPREAD_BPS` | `1` |  | Half spread assumed when there is no bid/ask (paper broker, crypto). |
| `TRADING_EXEC_TICK_S` | `1` |  | How often working orders are checked. |

## Portfolio-level risk

| Variable | Default | Secret | Meaning |
|---|---|---|---|
| `TRADING_PORTFOLIO_ENABLED` | `false` |  | Turn portfolio-level risk on. |
| `TRADING_PORTFOLIO_MAX_WEIGHT` | `0.10` |  | Max share of equity in one symbol. |
| `TRADING_PORTFOLIO_MAX_SECTOR` | `0.30` |  | Max share in one sector. |
| `TRADING_PORTFOLIO_MAX_CLUSTER` | `0.15` |  | Max in correlated symbols. |
| `TRADING_PORTFOLIO_CORR_THRESHOLD` | `0.80` |  | Correlation that clusters. |
| `TRADING_PORTFOLIO_MAX_GROSS` | `1.0` |  | Max gross weight. |
| `TRADING_PORTFOLIO_MAX_NET` | `1.0` |  | Max net weight. |
| `TRADING_PORTFOLIO_TARGET_VOL` | `0.12` |  | Volatility target; 0 = off. |
| `TRADING_PORTFOLIO_SECTORS_FILE` | `config/sectors.yaml` |  | Sector map. |
| `TRADING_PORTFOLIO_ALLOW_SHORT` | `false` |  | Allow short weights. |
| `TRADING_PORTFOLIO_FRACTIONAL` | `false` |  | Fractional quantities. |
| `TRADING_SLEEVE_ENABLED` | `false` |  | Paper only: hold a 60/40 share and bond fund mix, rebalanced monthly. |
| `TRADING_SLEEVE_PCT` | `0.20` |  | Share of the account in the fund mix. |
| `TRADING_SLEEVE_FUNDS` | `SPY:0.6,AGG:0.4` |  | The funds in the mix and their weights. |
| `TRADING_FUND_SIGNAL_ENABLED` | `false` |  | Phone message each month saying which funds a trend rule would hold. Never trades. |
| `TRADING_UK_BANK_RATE` | `4.0` |  | Bank Rate in per cent, for the forward record's pound yardsticks. |
| `TRADING_SWEEP_ENABLED` | `true` |  | Built-in paper account only: idle cash earns a T-bill ETF's total return. |
| `TRADING_SWEEP_SYMBOL` | `SGOV` |  | Fund the sweep follows. |

## Deposits and withdrawals

| Variable | Default | Secret | Meaning |
|---|---|---|---|
| `TRADING_FUNDING_MAX_DEPOSIT` | `10000` |  | Largest deposit. |
| `TRADING_FUNDING_MAX_WITHDRAWAL` | `1000` |  | Largest withdrawal. |
| `TRADING_FUNDING_MAX_DAILY_WITHDRAWAL` | `2500` |  | Withdrawals per UTC day. |
| `TRADING_FUNDING_COOLING_OFF_HOURS` | `48` |  | New bank account to first withdrawal. |
| `TRADING_FUNDING_MAX_PENDING` | `3` |  | Unconfirmed + in-flight transfers. |
| `TRADING_FUNDING_MATCH_WINDOW_DAYS` | `5` |  | Business days a manual transfer may take to show up at Alpaca. |
| `TRADING_FUNDING_EXTERNAL_GRACE_HOURS` | `48` |  | Wait before booking cash nobody requested. |
| `TRADING_FUNDING_STALE_DAYS` | `10` |  | Fail unmatched manual transfers after. |

## Phone alerts and push

| Variable | Default | Secret | Meaning |
|---|---|---|---|
| `TRADING_HEARTBEAT_URL` |  | yes | https address pinged while the engine answers (a dead man's switch). |
| `TRADING_NOTIFY_NTFY_TOPIC` |  | yes | ntfy topic; empty = alerts off. Treat it as a secret on public ntfy.sh. |
| `TRADING_NOTIFY_NTFY_URL` | `https://ntfy.sh` |  | ntfy server. |
| `TRADING_NOTIFY_NTFY_TOKEN` |  | yes | ntfy access token. |
| `TRADING_PUSH_VAPID_PRIVATE_KEY` |  | yes | Web Push signing key. |
| `TRADING_PUSH_VAPID_SUBJECT` |  |  | mailto: or https: contact for Web Push. |
| `TRADING_PUSH_DISABLED` | `0` |  | 1 = no Web Push. |

## Web dashboard

| Variable | Default | Secret | Meaning |
|---|---|---|---|
| `DASHBOARD_HOST` | `127.0.0.1` |  | Dashboard bind address. |
| `DASHBOARD_PORT` | `8050` |  | Dashboard port. |
| `DASHBOARD_DEBUG` | `false` |  | Dash debug mode (never on a server). |
| `TRADING_DASHBOARD_PASSWORD` |  | yes | Dashboard login (12+ chars). Empty = API token, else a one-time password. |
| `TRADING_DASHBOARD_BOOK` |  |  | Book to show; empty = latest run. |
| `TRADING_DASHBOARD_API_URL` |  |  | Live engine API for the dashboard. |
| `TRADING_DASHBOARD_SECURE_COOKIE` | `0` |  | 1 when served over HTTPS. |

## Statements, tax exports, retention

| Variable | Default | Secret | Meaning |
|---|---|---|---|
| `TRADING_REPORTING_FX_FILE` |  |  | CSV of USD-per-GBP rates for UK gains. |
| `TRADING_REPORTING_TZ` | `UTC` |  | Time zone for statements. |
| `TRADING_RETENTION_SNAPSHOT_DAYS` | `90` |  | Keep balance snapshots (0 = all). |
| `TRADING_RETENTION_EVENTS_DAYS` | `180` |  | Keep activity events (0 = all). |

## Other integrations

| Variable | Default | Secret | Meaning |
|---|---|---|---|
| `TRADING_CORPUS_DIR` |  |  | Folder with the real-price test data (docs/price-corpus.md); research only. |
| `TRADING_SHADOW_CHALLENGERS` |  |  | Comma list of strategies.yaml ids to run as shadow challengers on live bars. |
| `TRADING_BENCH_CACHE` | `~/.cache/trading-ai/bench` |  | Research only: cache folder for benchmark price data. |
| `TRADING_ARENA_DIR` |  |  | Research only: where the strategy arena keeps its trial ledger and leaderboard. |
| `BINANCE_API_KEY` |  | yes | Binance key (unused by the engine). |
| `BINANCE_SECRET_KEY` |  | yes | Binance secret. |
| `NEWS_API_KEY` |  | yes | newsapi.org key. |
| `ALPHA_VANTAGE_KEY` |  | yes | alphavantage.co key. |
| `IB_HOST` | `127.0.0.1` |  | Interactive Brokers gateway host. |
| `IB_PORT` | `7497` |  | Interactive Brokers gateway port. |
| `IB_CLIENT_ID` | `1` |  | Interactive Brokers client id. |
