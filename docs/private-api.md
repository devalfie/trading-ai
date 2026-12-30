# Private phone API

A small, token-protected HTTP API that lets the Android app see what the
trading engine is doing. It runs inside `trading-ai run`, next to the engine.

It matches the app's contract (`docs/mobile-api.md`). Extra fields may appear;
the app ignores unknown keys.

## What it can and can't do

| Endpoint | Token | What it does |
|---|---|---|
| `GET /api/v1/account` | read | Cash, equity, buying power, total/daily/weekly P&L, drawdown, paper or live |
| `GET /api/v1/positions` | read | Open positions with unrealised P&L |
| `GET /api/v1/trades?limit=50&cursor=…` | read | Closed trades, newest first |
| `GET /api/v1/status` | read | Whether the engine is paused or risk-halted |
| `POST /api/v1/control/pause` | control | Stop placing **new** orders. Open positions are left alone. |
| `GET /api/v1/equity?range=1m` | read | Equity curve from saved balance snapshots |
| `GET /api/v1/pnl/daily?days=30` | read | P&L per day, deposits/withdrawals excluded |
| `GET /api/v1/performance` | read | Win rate, profit factor, Sharpe/Sortino, drawdown, exposure by symbol |
| `GET /api/v1/activity` | read | Engine activity feed (signals, orders, blocked orders, pauses) |
| `GET /healthz`, `GET /readyz` | none | Liveness, and whether the broker is connected (private network only) |
| `GET /api/v1/risk` | read | Hard limits, orders used this minute/day, gross exposure, circuit breaker state, last 50 blocked orders |
| `POST /api/v1/control/resume` | control | Allow orders again. Also clears a circuit-breaker trip or a kill, and re-bases the loss limits at current equity |
| `POST /api/v1/control/kill` | control | Kill switch: pause, block new trades, cancel waiting buys and close **every** position. Anything it can't close is alerted and retried until nothing is held or you resume, also after a restart. Body must be `{"confirm": "KILL"}` |

There is no endpoint that places orders, changes settings, or moves money
(no deposits or withdrawals). A test fails if one is ever added by accident.

## Security model

1. **Private network only.** The server binds to `127.0.0.1` by default and
   refuses to start on `0.0.0.0`, a LAN address, or a public address. Every
   request from outside loopback and Tailscale's ranges (`100.64.0.0/10`,
   `fd7a:115c:a1e0::/48`) is rejected before the token is even checked.
2. **HTTPS via Tailscale.** `tailscale serve` puts a real HTTPS certificate in
   front of the local server, reachable only by devices on your tailnet.
3. **Two tokens.**
   - `TRADING_API_TOKEN`: read-only, stored on the phone.
   - `TRADING_API_CONTROL_TOKEN`: only this one can pause/resume. Leave it
     unset and the control endpoints are switched off completely, so a leaked
     phone token can never change trading.
4. **No API docs served** (`/docs` and `/openapi.json` return 404), no access
   log (so tokens never land in log files), and failed auth attempts are logged
   with the caller's address.

To revoke a token, replace it in `.env` and restart the engine.

## Setup

```bash
pip install -e ".[api]"

trading-ai mobile-token            # prints TRADING_API_TOKEN=...
trading-ai mobile-token --control  # optional: TRADING_API_CONTROL_TOKEN=...
# paste both lines into .env

trading-ai run --symbols AAPL,MSFT --paper --with-api

# on the same machine, once:
tailscale serve --bg 8765
# the phone (on your tailnet) now uses https://<machine-name>.<tailnet>.ts.net/api/v1
```

Alternative without `tailscale serve`: `--api-host <your 100.x Tailscale IP>`.
That works, but it is plain HTTP inside the tailnet (WireGuard still
encrypts it), and the app expects HTTPS, so `tailscale serve` is preferred.

## Known gaps

- **Trade history is rebuilt from the paper broker's in-memory fills.** It
  is lost on restart, and with Alpaca the list is empty for now. Plug a
  database-backed `TradeSource` into `create_app()` once trades are saved.
- **Daily/weekly P&L reset only when the engine restarts.** This is the
  existing behaviour of the engine's portfolio tracker.
- **No rate limit on wrong tokens.** That is acceptable behind Tailscale, and
  a token is 43 random characters, but worth adding if the API is ever exposed
  more widely.

## Hard limits and circuit breaker

Every order passes a final pre-trade gate (`src/trading_ai/risk/limits.py`)
after the strategy's own risk checks and before the broker. Orders that only
shrink a position are always allowed, so the system can always get out.
Set limits in `.env` (defaults shown):

| Variable | Default | Blocks an order when |
|---|---|---|
| `TRADING_LIMIT_MAX_ORDER_VALUE` | 25000 | the order's value is larger |
| `TRADING_LIMIT_MAX_POSITION_VALUE` | 50000 | the symbol's position would be larger |
| `TRADING_LIMIT_MAX_GROSS_EXPOSURE` | 1.0 | all positions together would exceed this multiple of equity |
| `TRADING_LIMIT_MAX_ORDERS_PER_MINUTE` | 10 | that many orders already went out in 60 s |
| `TRADING_LIMIT_MAX_ORDERS_PER_DAY` | 200 | that many orders already went out today (UTC) |
| `TRADING_LIMIT_PRICE_BAND_PCT` | 0.05 | a limit/stop price is this far from the last price |
| `TRADING_LIMIT_ALLOWED_SYMBOLS` | (any) | the symbol isn't in this comma-separated list |

The circuit breaker checks equity every cycle and **pauses the engine** when
equity falls `TRADING_LIMIT_DAILY_LOSS_LIMIT_PCT` (default 0.03) below the
day's starting equity, or `TRADING_LIMIT_MAX_DRAWDOWN_PCT` (default 0.10)
below its peak. It stays paused until you resume, which accepts the losses
so far and protects against further losses from that point.

## Reconciliation and persistent paper accounts

The broker is the source of truth. On start, `trading-ai run` saves any open
broker orders the database didn't know about and compares the positions
implied by recorded fills with the broker's real positions. Differences at
start (positions opened before the database existed, trades made by hand
while the engine was off) are shown and accepted as the starting point.

Every cycle after that the comparison repeats. A **new** difference that
lasts two cycles in a row means a fill happened that the engine didn't
record, so the engine pauses itself. `GET /api/v1/status` shows
`reconciliation_ok` and `reconciliation_issues`. Resuming accepts the
broker's positions as correct.

Every order carries a unique client order id (`tai-…`). Alpaca uses it as an
idempotency key: if a submit times out after Alpaca accepted the order, the
engine finds the order by that id instead of sending a duplicate.

Paper runs normally start from fresh capital. To keep one simulated account
across restarts, give it a name:

```bash
trading-ai run --paper-book main     # or TRADING_AI_PAPER_BOOK=main in .env
```

Cash and positions are restored from the database on every start.

## Protective exits (stop-loss / take-profit)

Every entry order carries a stop-loss (from the signal, or ATR-based) and a
take-profit (from the signal, or the stop distance × the minimum reward:risk).
The engine checks each open position every cycle and closes it when a level
is crossed. Levels are saved in the database and survive restarts; they show
up as `stop_loss` / `take_profit` in `GET /api/v1/positions`.

Pause stops new entries but **not** protective exits. Optional settings:

| Variable | Default | Effect |
|---|---|---|
| `TRADING_EXIT_TRAILING_PCT` | off | Stop follows the best price by this fraction (e.g. `0.05`) and never moves back |
| `TRADING_EXIT_CHECK_SECONDS` | 60 | Stop/target checks between bars, sell-only; 0 = bar closes only |
| `TRADING_EXIT_DEFAULT_STOP_PCT` | off | Stop for positions with no levels (e.g. opened by hand); off so your own holdings are never sold unless you ask |

Prices are checked once per cycle, so a gap can fill beyond the stop.

On a dividend's ex-date the price falls by the amount paid, so the engine takes the
same amount off the saved stop and target, once. If Yahoo lists the dividend late or
can't be read, the levels stay as they were, so a holding may be sold too early. A level
set on or after the ex-date is already in the new prices and is left alone.

### Broker-side brackets (Alpaca, opt-in)

`TRADING_ALPACA_BRACKET_ORDERS=1` sends whole-share entries as Alpaca bracket
orders (`gtc`), so Alpaca itself holds the stop-loss and take-profit even while
the engine is down or between cycles. The engine then doesn't race those legs;
when one fills, the fill is picked up from Alpaca's order history and recorded.
Closing a position (exit, kill switch) cancels its open legs first.
Fractional entries fall back to engine-side exits.

Fills the engine didn't place (bracket legs, trades you make by hand on
Alpaca's site) are recorded automatically each cycle, so trade history and
reconciliation stay in step with the broker.
