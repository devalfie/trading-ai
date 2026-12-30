# Security model

trading-ai controls real money, so the private phone API is built on the
assumption that something will eventually go wrong: a phone gets stolen, a
token leaks, someone joins your Wi-Fi, or the server itself is compromised.
This page lists those threats and the control that answers each one.

## Layers at a glance

| Layer | Where | What it does |
|---|---|---|
| Private network only | `api/config.py`, `api/app.py` | API binds to loopback or a Tailscale IP; requests from any other address get 403 before auth runs. |
| HTTPS | `tailscale serve` | Phone ↔ server traffic is encrypted by Tailscale; the API itself never listens on a public interface. |
| Three tokens | `TRADING_API_TOKEN`, `..._CONTROL_TOKEN`, `..._FUNDING_TOKEN` | Read, control (pause/resume/kill) and money movement are separate secrets. Unset = that power is off. |
| Lockout | `api/security.py` | 10 failed auth attempts in 10 min → caller blocked for 15 min (429 + `Retry-After`). |
| Write rate limit | `api/security.py` | POST/PUT/PATCH/DELETE limited per token (30/min, burst 10). |
| Body cap | `api/security.py` | Write bodies over 16 KiB are refused with 413, including chunked uploads. |
| Response headers | `api/security.py` | `Cache-Control: no-store`, `nosniff`, `no-referrer`, `X-Frame-Options: DENY`, deny-all CSP. |
| Funding confirmation | `funding/service.py` | Every transfer needs a one-time challenge plus the amount typed again; daily limits; audit log. |
| Phone side | Android app | Biometric unlock, tokens in Android Keystore, `FLAG_SECURE`, kill switch needs typed `KILL` + biometric. |
| Alerts | `notify/` | Push notification for every fill, blocked order, exit, pause, kill, breaker trip, funding request/confirm/settle and reconciliation mismatch. |
| Token rotation | `api/security.rotate_token` | Replaces a token in `.env` atomically (mode 0600); restart to apply. |

## Threats and answers

### Stolen or lost phone

* The app needs biometrics or the device PIN on every open, and tokens live in
  the Android Keystore, so a locked phone yields nothing.
* If the thief gets past the lock: the read token only shows data. Pausing,
  the kill switch and moving money each need their own token, and money
  movement additionally needs biometrics + the challenge + the amount typed
  again inside the app.
* You find out quickly: a pause, kill or withdrawal request you didn't make
  shows up as a push alert on your other devices subscribed to the topic.
* Response: rotate all three tokens (below), restart, re-enter them on the
  new phone. Remove the old device from your tailnet in the Tailscale admin
  console so it can't even reach the server.

### Leaked token (screenshot, logs, clipboard)

* The token alone is useless off your tailnet: the API only accepts requests
  from loopback/Tailscale addresses.
* A leaked **read** token cannot change anything. A leaked **control** token
  can pause or kill (safe failure: trading stops, money stays). A leaked
  **funding** token can only *request* transfers to bank accounts already
  saved from the server's CLI; confirmation still needs the challenge, and
  you get a "Withdrawal requested" alert.
* Guessing tokens is not feasible: tokens are ≥ 32 random characters and the
  lockout allows about 10 guesses per 10 minutes per caller.
* The API never logs tokens; the rate limiter keys on a truncated SHA-256 of
  the token, not the token itself.
* Response: `rotate_token` the affected variable and restart.

### Attacker on your LAN / Wi-Fi

* The API refuses to bind to `0.0.0.0` or a LAN address unless you force it,
  and rejects requests from non-Tailscale addresses even if it is reachable.
* Traffic from the phone is WireGuard-encrypted by Tailscale, so it can't be
  read or modified on the Wi-Fi.
* Anything that does reach the API is subject to the lockout and rate limits.

### Another device on your tailnet

* It can reach the API but still needs a token. Failed attempts lock it out.
* Behind `tailscale serve` every request arrives from 127.0.0.1, so the lockout
  keys on the `Tailscale-User-Login` header Serve adds (Serve strips any copy
  sent by the client), then on the right-most `X-Forwarded-For`, then on the
  peer address. Headers are only trusted when the TCP peer is loopback.
* Limit who can reach the server with Tailscale ACLs (only your phone → server:443).
* Caveat: requests from tagged devices carry no login header and may share one
  key; a misbehaving device can then lock the phone out for 15 minutes. That
  is the intended trade-off (denial of service beats a guessed token).

### Compromised server

This is the worst case and no API control can fully answer it: whoever owns
the machine has the broker keys in `.env`. What limits the damage:

* Broker API keys should be scoped as tightly as your broker allows, and
  Alpaca withdrawals are not possible with trading keys at all (transfers go
  through the Broker API / dashboard only).
* Hard risk limits, the circuit breaker and protective exits cap how much the
  engine itself can lose per day.
* `.env` is written with mode 0600 by `rotate_token`; keep the disk encrypted
  and the machine patched.
* Push alerts go out through a separate service (ntfy), so you still see
  unexpected fills or transfers even if the API is tampered with.
* Response: kill switch from the phone or CLI, revoke broker keys on the
  broker's site, rotate every token, restore from a known-good backup.

## Configuration

All optional; the defaults are shown.

```dotenv
# Failed-auth lockout
TRADING_API_LOCKOUT_MAX_FAILURES=10
TRADING_API_LOCKOUT_WINDOW_SECONDS=600
TRADING_API_LOCKOUT_SECONDS=900
# Write routes, per token
TRADING_API_WRITE_RATE_PER_MINUTE=30
TRADING_API_WRITE_BURST=10
TRADING_API_MAX_BODY_BYTES=16384

# Phone alerts via ntfy (alerts are off until a topic is set)
TRADING_NOTIFY_NTFY_URL=https://ntfy.sh
TRADING_NOTIFY_NTFY_TOPIC=
TRADING_NOTIFY_NTFY_TOKEN=
```

## Phone alerts

Alerts use [ntfy](https://ntfy.sh): install the ntfy Android app, subscribe to
your topic, and set the same topic on the server.

* **Private topic.** On public ntfy.sh anyone who knows a topic can read it.
  The server refuses a topic shorter than 20 characters there unless a token
  is set. Use a random topic (e.g. the output of `trading-ai mobile-token`),
  or better, self-host ntfy on your tailnet with access control and a token.
* **HTTPS only**, except `http://localhost` for a server on the same machine.
* **Never blocks trading.** Alerts are sent on a background thread with a
  bounded queue and a 5 s timeout; failures are logged and dropped.
* **No spam.** 20 alerts/min (burst 10) and identical alerts within 60 s are
  dropped. Urgent alerts (kill switch, circuit breaker, reconciliation
  mismatch) always go out.
* **No secrets in alerts.** Funding alerts include direction, amount and a
  short reference, never the confirmation challenge.

| Event | Title | Priority |
|---|---|---|
| Order filled | Bought / Sold SYMBOL | default |
| Partial fill | Partly filled SYMBOL | low |
| Order rejected | Order rejected: SYMBOL | high |
| Order blocked by risk gate | Order blocked: SYMBOL | default |
| Protective stop/target exit | Protective exit: SYMBOL | high |
| Paused (manual) | Trading paused | high |
| Paused by reconciliation | Reconciliation mismatch: trading paused | urgent |
| Resumed | Trading resumed | default |
| Kill switch | KILL SWITCH: closing all positions | urgent |
| Kill switch could not close something (repeats hourly) | KILL SWITCH: still holding positions | urgent |
| A stop-loss or other sale failed (repeats hourly) | Could not sell: AAPL | urgent |
| Circuit breaker | Circuit breaker tripped | urgent |
| Deposit/withdrawal requested, confirmed, cancelled | Withdrawal requested … | high |
| Deposit/withdrawal settled | Funding settled | high |
| Engine error | Engine error | default |

Titles get a `[paper] ` prefix when the engine is in paper mode.

## Web dashboard

`trading-ai dashboard` (or `run --with-dashboard`) serves a password-protected page.
Nothing, including Dash callbacks and assets, is served before login.

| Variable | Purpose |
|---|---|
| `TRADING_DASHBOARD_PASSWORD` | Login secret, 12+ characters. Unset: falls back to `TRADING_API_TOKEN`, else a one-time password is printed at startup. |
| `TRADING_DASHBOARD_SECURE_COOKIE` | Set `1` when served over HTTPS so the session cookie is `Secure`. |
| `TRADING_DASHBOARD_BOOK` | Which book to show (`alpaca:<account>`, `paper:NAME`); default is the latest run's book. Same as `--book`. |
| `TRADING_DASHBOARD_API_URL` | Optional URL of the engine's API (e.g. `http://127.0.0.1:8765`) for live state. |

Keep it on `127.0.0.1` and reach it through `tailscale serve`, like the phone API.
Any other address is refused, by the dashboard itself and by `trading-ai config check`.

## Rotating a token

```python
from trading_ai.api.security import rotate_token
print(rotate_token(".env", "TRADING_API_CONTROL_TOKEN"))
```

The new value is printed once; copy it into the phone app, then restart the
server (the running process keeps the old token until then). Only the three
`TRADING_API_*TOKEN` variables can be rotated.

## Wiring (for maintainers)

The modules are standalone; the app entry point wires them:

```python
from trading_ai.api.security import install_security
from trading_ai.notify import attach_funding_notifier, attach_notifier, notifier_from_env

app = create_app(engine, settings, ...)
install_security(app, settings)            # outermost middleware

notifier = notifier_from_env()             # None if TRADING_NOTIFY_NTFY_TOPIC unset
if notifier is not None:
    attach_notifier(engine, notifier)
    if funding is not None:
        attach_funding_notifier(funding, notifier)
```

Status codes the phone should handle: **429** (locked out or rate limited:
wait `Retry-After` seconds, don't retry sooner) and **413** (request too big).
