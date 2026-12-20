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
| `POST /api/v1/control/resume` | control | Allow orders again |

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
