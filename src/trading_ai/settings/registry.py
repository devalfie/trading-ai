"""
Every environment variable the system reads, in one list.

This list drives three things, so they can't drift apart:

* ``docs/configuration.md`` (``trading-ai config docs --write``),
* which values the log redactor masks (``secret=True``),
* which variables accept a ``<NAME>_FILE`` twin (all secrets).

A test scans ``src/`` for ``TRADING_*`` / ``ALPACA_*`` names and fails if one
is missing here, so a new variable can't ship undocumented.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Var:
    name: str
    section: str
    default: str
    help: str
    secret: bool = False


SECTIONS: dict[str, str] = {
    "app": "Application",
    "database": "Trade history database",
    "broker": "Broker and market data",
    "api": "Private phone API",
    "security": "API brute-force protection",
    "limits": "Hard trading limits",
    "exits": "Exits",
    "execution": "Order execution quality",
    "portfolio": "Portfolio-level risk",
    "funding": "Deposits and withdrawals",
    "notify": "Phone alerts and push",
    "dashboard": "Web dashboard",
    "reporting": "Statements, tax exports, retention",
    "other": "Other integrations",
}

_V = Var

VARS: tuple[Var, ...] = (
    # app
    _V("TRADING_AI_ENV", "app", "development", "development | staging | production."),
    _V("TRADING_AI_LOG_LEVEL", "app", "INFO", "DEBUG | INFO | WARNING | ERROR."),
    _V("TRADING_AI_LOG_FILE", "app", "logs/trading.log", "Where the full log goes."),
    _V("TRADING_AI_LOG_JSON", "app", "0", "1 = one JSON object per log line (for a log shipper)."),
    _V("TRADING_AI_STRATEGIES_FILE", "app", "config/strategies.yaml",
       "Which strategies run, live or shadow."),
    _V("TRADING_AI_BROKER", "app", "paper", "paper | alpaca (deploy/run-engine.sh)."),
    _V("TRADING_AI_MODE", "app", "paper", "paper | live (deploy/run-engine.sh)."),
    _V("TRADING_AI_CONFIRM_LIVE", "app", "",
       "Must be I_UNDERSTAND_REAL_MONEY for an unattended live start."),
    _V("TRADING_AI_PAPER_BOOK", "app", "", "Name of a saved paper account (--paper-book)."),
    _V("TRADING_AI_STANDBY", "app", "",
       "1 = hot standby: wait for this book's lease, then take over (--standby)."),
    # database
    _V("TRADING_AI_DATABASE_URL", "database", "sqlite:///data/trading.db",
       "SQLAlchemy URL. Postgres: postgresql+psycopg://user:pass@host/db. "
       "The password part is masked in logs.", secret=True),
    _V("POSTGRES_PASSWORD", "database", "", "Password for the compose postgres profile.",
       secret=True),
    _V("TRADING_FUNDING_BACKFILL_BOOK", "database", "",
       "Only for the schema v6 upgrade: the book that existing deposits/withdrawals belong "
       "to when the database has several."),
    _V("TRADING_AI_BACKUP_DIR", "database", "data/backups", "Where nightly backups go."),
    _V("TRADING_AI_BACKUP_COPY_DIR", "database", "",
       "Second folder for the newest backup (USB drive or synced folder)."),
    _V("TRADING_AI_DRILL_SCRATCH_URL", "database", "",
       "Scratch Postgres for the monthly restore drill (trading-ai db drill).", secret=True),
    _V("TRADING_AI_V7_BACKUP_DONE", "database", "",
       "Postgres only: set 1 after taking a backup, to allow the schema v7 exact-money "
       "upgrade. SQLite files are backed up automatically."),
    # broker
    _V("ALPACA_API_KEY", "broker", "", "Alpaca key id.", secret=True),
    _V("ALPACA_SECRET_KEY", "broker", "", "Alpaca secret key.", secret=True),
    _V("ALPACA_BASE_URL", "broker", "https://paper-api.alpaca.markets",
       "Paper or live trading endpoint."),
    _V("ALPACA_DATA_FEED", "broker", "iex", "iex (free) | sip (paid)."),
    _V("TRADING_ALPACA_BRACKET_ORDERS", "broker", "0",
       "1 = send stop/take-profit as Alpaca bracket orders."),
    _V("TRADING_ALPACA_DAY_STOPS", "broker", "1",
       "1 = also rest each stop-loss at Alpaca as a day order (survives sleep/crash)."),
    _V("TRADING_AI_DATA_PROVIDER", "broker", "yfinance", "yfinance | alpaca | synthetic | csv."),
    # api
    _V("TRADING_API_TOKEN", "api", "", "Read token for the phone (trading-ai mobile-token). "
       "Empty = phone API off.", secret=True),
    _V("TRADING_API_CONTROL_TOKEN", "api", "", "Pause/resume/kill token. Empty = controls off.",
       secret=True),
    _V("TRADING_API_FUNDING_TOKEN", "api", "",
       "Deposit/withdraw token. Empty = no money movement from the phone.", secret=True),
    _V("TRADING_API_HOST", "api", "127.0.0.1", "Bind address: loopback or a Tailscale 100.x IP."),
    _V("TRADING_API_PORT", "api", "8765", "API port."),
    _V("TRADING_METRICS_TOKEN", "api", "",
       "Bearer token for /metrics from off-box scrapers (loopback needs none).", secret=True),
    _V("TRADING_API_PUBLIC_URL", "api", "", "HTTPS URL the phone pairs with (tailscale serve)."),
    _V("TRADING_API_PIN_SET", "api", "", "Certificate pins for pairing (default ISRG X1+X2)."),
    # security
    _V("TRADING_API_LOCKOUT_MAX_FAILURES", "security", "10", "Failed logins before lockout."),
    _V("TRADING_API_LOCKOUT_WINDOW_SECONDS", "security", "600", "Window for counting failures."),
    _V("TRADING_API_LOCKOUT_SECONDS", "security", "900", "How long a lockout lasts."),
    _V("TRADING_API_WRITE_RATE_PER_MINUTE", "security", "30", "Write requests per minute."),
    _V("TRADING_API_WRITE_BURST", "security", "10", "Write burst size."),
    _V("TRADING_API_MAX_BODY_BYTES", "security", "16384", "Largest request body."),
    # limits
    _V("TRADING_LIMIT_MAX_ORDER_VALUE", "limits", "25000", "Notional of one order."),
    _V("TRADING_LIMIT_MAX_POSITION_VALUE", "limits", "50000", "Notional of one symbol."),
    _V("TRADING_LIMIT_MAX_GROSS_EXPOSURE", "limits", "1.0", "Gross exposure / equity."),
    _V("TRADING_LIMIT_MAX_ORDERS_PER_MINUTE", "limits", "10", "Order rate per minute."),
    _V("TRADING_LIMIT_MAX_ORDERS_PER_DAY", "limits", "200", "Orders per day."),
    _V("TRADING_LIMIT_PRICE_BAND_PCT", "limits", "0.05", "Reject prices this far from last."),
    _V("TRADING_LIMIT_DAILY_LOSS_LIMIT_PCT", "limits", "0.03", "Circuit breaker: daily loss."),
    _V("TRADING_LIMIT_MAX_DRAWDOWN_PCT", "limits", "0.10", "Circuit breaker: drawdown."),
    _V("TRADING_LIMIT_ALLOWED_SYMBOLS", "limits", "", "Comma list; empty = any symbol."),
    _V("TRADING_CONTROLS_LOOSEN_DELAY_MINUTES", "limits", "60",
       "Wait before a limit raised from the phone applies (min 15)."),
    # exits
    _V("TRADING_EXIT_TRAILING_PCT", "exits", "", "Trailing stop, 0-1. Empty = off."),
    _V("TRADING_EXIT_DEFAULT_STOP_PCT", "exits", "", "Stop for positions without one, 0-1."),
    _V("TRADING_EXIT_CHECK_SECONDS", "exits", "60",
       "Stop/target checks between bars. 0 = bar closes only; else at least 15."),
    _V("TRADING_EXIT_EMERGENCY_MULT", "exits", "1",
       "Emergency stop distance as a multiple of the signal's stop, 1-10; the signal's "
       "stop then applies at the bar's close. 1 = off."),
    _V("TRADING_EXIT_INTRADAY_TARGETS", "exits", "false",
       "Also take profits between bars. Off: at the close; stops are checked either way."),
    # portfolio
    _V("TRADING_PORTFOLIO_ENABLED", "portfolio", "false", "Turn portfolio-level risk on."),
    _V("TRADING_PORTFOLIO_MAX_WEIGHT", "portfolio", "0.10", "Max share of equity in one symbol."),
    _V("TRADING_PORTFOLIO_MAX_SECTOR", "portfolio", "0.30", "Max share in one sector."),
    _V("TRADING_PORTFOLIO_MAX_CLUSTER", "portfolio", "0.15", "Max in correlated symbols."),
    _V("TRADING_PORTFOLIO_CORR_THRESHOLD", "portfolio", "0.80", "Correlation that clusters."),
    _V("TRADING_PORTFOLIO_MAX_GROSS", "portfolio", "1.0", "Max gross weight."),
    _V("TRADING_PORTFOLIO_MAX_NET", "portfolio", "1.0", "Max net weight."),
    _V("TRADING_PORTFOLIO_TARGET_VOL", "portfolio", "0.12", "Volatility target; 0 = off."),
    _V("TRADING_PORTFOLIO_SECTORS_FILE", "portfolio", "config/sectors.yaml", "Sector map."),
    _V("TRADING_PORTFOLIO_ALLOW_SHORT", "portfolio", "false", "Allow short weights."),
    _V("TRADING_PORTFOLIO_FRACTIONAL", "portfolio", "false", "Fractional quantities."),
    # fund sleeve (built-in paper account only)
    _V("TRADING_SLEEVE_ENABLED", "portfolio", "false",
       "Paper only: hold a 60/40 share and bond fund mix, rebalanced monthly."),
    _V("TRADING_SLEEVE_PCT", "portfolio", "0.20", "Share of the account in the fund mix."),
    _V("TRADING_SLEEVE_FUNDS", "portfolio", "SPY:0.6,AGG:0.4",
       "The funds in the mix and their weights."),
    _V("TRADING_MAX_ETF_POSITION_PCT", "risk", "",
       "Cap per broad fund, for signal trades too (default: the per-position cap; at most 0.30)."),
    _V("TRADING_FUND_SIGNAL_ENABLED", "portfolio", "false",
       "Phone message each month saying which funds a trend rule would hold. Never trades."),
    _V("TRADING_UK_BANK_RATE", "portfolio", "4.0",
       "Bank Rate in per cent, for the forward record's pound yardsticks."),
    # cash sweep (paper only)
    _V("TRADING_SWEEP_ENABLED", "portfolio", "true",
       "Built-in paper account only: idle cash earns a T-bill ETF's total return."),
    _V("TRADING_SWEEP_SYMBOL", "portfolio", "SGOV", "Fund the sweep follows."),
    # funding
    _V("TRADING_FUNDING_MAX_DEPOSIT", "funding", "10000", "Largest deposit."),
    _V("TRADING_FUNDING_MAX_WITHDRAWAL", "funding", "1000", "Largest withdrawal."),
    _V("TRADING_FUNDING_MAX_DAILY_WITHDRAWAL", "funding", "2500", "Withdrawals per UTC day."),
    _V("TRADING_FUNDING_COOLING_OFF_HOURS", "funding", "48",
       "New bank account to first withdrawal."),
    _V("TRADING_FUNDING_MAX_PENDING", "funding", "3", "Unconfirmed + in-flight transfers."),
    _V("TRADING_FUNDING_MATCH_WINDOW_DAYS", "funding", "5",
       "Business days a manual transfer may take to show up at Alpaca."),
    _V("TRADING_FUNDING_EXTERNAL_GRACE_HOURS", "funding", "48",
       "Wait before booking cash nobody requested."),
    _V("TRADING_FUNDING_STALE_DAYS", "funding", "10", "Fail unmatched manual transfers after."),
    # notify
    _V("TRADING_HEARTBEAT_URL", "notify", "",
       "https address pinged while the engine answers (a dead man's switch).", secret=True),
    _V("TRADING_NOTIFY_NTFY_TOPIC", "notify", "",
       "ntfy topic; empty = alerts off. Treat it as a secret on public ntfy.sh.", secret=True),
    _V("TRADING_NOTIFY_NTFY_URL", "notify", "https://ntfy.sh", "ntfy server."),
    _V("TRADING_NOTIFY_NTFY_TOKEN", "notify", "", "ntfy access token.", secret=True),
    _V("TRADING_PUSH_VAPID_PRIVATE_KEY", "notify", "", "Web Push signing key.", secret=True),
    _V("TRADING_PUSH_VAPID_SUBJECT", "notify", "", "mailto: or https: contact for Web Push."),
    _V("TRADING_PUSH_DISABLED", "notify", "0", "1 = no Web Push."),
    # dashboard
    _V("DASHBOARD_HOST", "dashboard", "127.0.0.1", "Dashboard bind address."),
    _V("DASHBOARD_PORT", "dashboard", "8050", "Dashboard port."),
    _V("DASHBOARD_DEBUG", "dashboard", "false", "Dash debug mode (never on a server)."),
    _V("TRADING_DASHBOARD_PASSWORD", "dashboard", "",
       "Dashboard login (12+ chars). Empty = API token, else a one-time password.",
       secret=True),
    _V("TRADING_DASHBOARD_BOOK", "dashboard", "", "Book to show; empty = latest run."),
    _V("TRADING_DASHBOARD_API_URL", "dashboard", "", "Live engine API for the dashboard."),
    _V("TRADING_DASHBOARD_SECURE_COOKIE", "dashboard", "0", "1 when served over HTTPS."),
    # execution
    _V("TRADING_EXEC_MODE", "execution", "off",
       "off | smart. smart = work engine market orders as marketable limits (TWAP if large)."),
    _V("TRADING_EXEC_LIMIT_OFFSET_BPS", "execution", "2", "Limit goes this far past the bid/ask."),
    _V("TRADING_EXEC_MAX_SLIPPAGE_BPS", "execution", "50",
       "Limit never further than this from the arrival mid."),
    _V("TRADING_EXEC_LIMIT_TIMEOUT_S", "execution", "20",
       "Cancel an unfilled limit after this many seconds."),
    _V("TRADING_EXEC_FALLBACK", "execution", "market",
       "market | cancel: what happens to the unfilled rest after the timeout."),
    _V("TRADING_EXEC_TWAP_MIN_NOTIONAL", "execution", "25000",
       "Orders at least this big (USD) are split into TWAP slices."),
    _V("TRADING_EXEC_TWAP_SLICES", "execution", "5", "Number of TWAP slices."),
    _V("TRADING_EXEC_TWAP_INTERVAL_S", "execution", "60", "Seconds between TWAP slices."),
    _V("TRADING_EXEC_HALF_SPREAD_BPS", "execution", "1",
       "Half spread assumed when there is no bid/ask (paper broker, crypto)."),
    _V("TRADING_EXEC_TICK_S", "execution", "1", "How often working orders are checked."),
    # reporting
    _V("TRADING_REPORTING_FX_FILE", "reporting", "", "CSV of USD-per-GBP rates for UK gains."),
    _V("TRADING_REPORTING_TZ", "reporting", "UTC", "Time zone for statements."),
    _V("TRADING_RETENTION_SNAPSHOT_DAYS", "reporting", "90", "Keep balance snapshots (0 = all)."),
    _V("TRADING_RETENTION_EVENTS_DAYS", "reporting", "180", "Keep activity events (0 = all)."),
    # other
    _V("TRADING_CORPUS_DIR", "other", "",
       "Folder with the real-price test data (docs/price-corpus.md); research only."),
    _V("TRADING_SHADOW_CHALLENGERS", "other", "",
       "Comma list of strategies.yaml ids to run as shadow challengers on live bars."),
    _V("TRADING_BENCH_CACHE", "other", "~/.cache/trading-ai/bench",
       "Research only: cache folder for benchmark price data."),
    _V("TRADING_ARENA_DIR", "other", "",
       "Research only: where the strategy arena keeps its trial ledger and leaderboard."),
    _V("BINANCE_API_KEY", "other", "", "Binance key (unused by the engine).", secret=True),
    _V("BINANCE_SECRET_KEY", "other", "", "Binance secret.", secret=True),
    _V("NEWS_API_KEY", "other", "", "newsapi.org key.", secret=True),
    _V("ALPHA_VANTAGE_KEY", "other", "", "alphavantage.co key.", secret=True),
    _V("IB_HOST", "other", "127.0.0.1", "Interactive Brokers gateway host."),
    _V("IB_PORT", "other", "7497", "Interactive Brokers gateway port."),
    _V("IB_CLIENT_ID", "other", "1", "Interactive Brokers client id."),
)

BY_NAME: dict[str, Var] = {v.name: v for v in VARS}
SECRET_NAMES: frozenset[str] = frozenset(v.name for v in VARS if v.secret)

# Names in .env.example that predate the engine's own variables and are not
# read by it (legacy config/settings.py). Accepted so the example passes.
LEGACY_NAMES: frozenset[str] = frozenset({
    "MAX_DAILY_LOSS_PCT", "MAX_WEEKLY_LOSS_PCT", "MAX_POSITION_SIZE_PCT",
    "MAX_PORTFOLIO_EXPOSURE_PCT", "MAX_CORRELATION", "MAX_LEVERAGE", "INITIAL_CAPITAL",
    "BASE_CURRENCY", "ML_MODEL_DIR", "ML_RETRAIN_FREQUENCY_DAYS", "ML_LOOKBACK_BARS",
    "ML_FEATURE_WINDOW",
})
