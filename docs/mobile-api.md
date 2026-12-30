# Mobile API (read-only) — draft contract

> **Status: proposal.** The trading-ai server does not serve this yet. The Android app in
> `android/` is written against this contract and ships a demo mode until it exists.

## Principles

- **Read-only.** Only `GET`. No endpoint can place orders, change settings or move money.
  Deposits and withdrawals will get their own, separately authorised design later.
- **HTTPS only**, ideally reachable only over a private network (for example Tailscale or
  WireGuard) rather than the open internet.
- **Bearer token** in `Authorization: Bearer <token>`. The token is read-only by design and
  can be revoked on the server. 401/403 means the token was refused.
- Times are ISO-8601 UTC strings (`2026-12-19T21:00:00Z`). Money is a JSON number in the
  account's `currency`. Unknown fields must be ignored by clients.

## `GET /api/v1/account`

`gbp` is an extra, approximate copy of the money figures in pounds: `{rate, rate_date, equity,
cash, total_pnl}`, where `rate` is dollars per pound on `rate_date`. It is `null` for a non-dollar
account or when there is no rate from the last four days, for example offline. `total_pnl` uses
the same day's rate, so it ignores how the pound has moved since the trades. Show it as "about".


Maps to `AccountInfo` + `PortfolioSnapshot`.

```json
{
  "account_id": "PA123",
  "currency": "USD",
  "cash": 61250.40,
  "equity": 104870.15,
  "buying_power": 122500.80,
  "total_pnl": 4870.15,
  "daily_pnl": -312.60,
  "current_drawdown": 0.021,
  "mode": "paper",
  "as_of": "2026-12-19T21:00:00Z"
}
```

`current_drawdown` is a fraction (0.021 = 2.1% below peak). `mode` is `paper` or `live`.

## `GET /api/v1/positions`

Maps to `Position`. Array, possibly empty.

```json
[
  {
    "symbol": "AAPL", "side": "buy", "quantity": 50,
    "avg_entry_price": 228.10, "last_price": 236.45,
    "market_value": 11822.50, "unrealised_pnl": 417.50,
    "stop_loss": 219.0, "take_profit": 251.0,
    "opened_at": "2026-12-11T14:31:00Z"
  }
]
```

`side` is `buy` (long) or `sell` (short). `last_price`, `stop_loss`, `take_profit`,
`opened_at` may be `null`.

## `GET /api/v1/trades?limit=50&cursor=<opaque>`

Maps to `Trade` (closed trades), newest first.

```json
{
  "items": [
    {
      "trade_id": "t-1004", "symbol": "NVDA", "side": "buy", "quantity": 40,
      "entry_price": 141.20, "exit_price": 148.75,
      "entry_time": "2026-12-16T14:35:00Z", "exit_time": "2026-12-18T16:10:00Z",
      "net_pnl": 298.40, "pnl_pct": 0.0528, "strategy": "ensemble"
    }
  ],
  "next_cursor": null
}
```

## v1.1 additions (server side shipped; app support in v0.2)

All read-token GETs. Analytics endpoints return `404` when the server runs
without a database (`--no-db`); the app should hide those screens then.

### `GET /api/v1/equity?range=1m&points=500`
`range` is `1d|1w|1m|3m|1y|all`. Oldest point first.
```json
{"range": "1m", "points": [{"t": "2026-12-01T15:00:00Z", "equity": 100000.0, "cash": 82000.0}],
 "as_of": "2026-12-20T10:00:00Z"}
```

### `GET /api/v1/pnl/daily?days=30`
Newest day first. `pnl` excludes deposits/withdrawals (`net_flows`).
```json
[{"date": "2026-12-19", "start_equity": 101200.0, "end_equity": 101650.0, "net_flows": 0.0,
  "pnl": 450.0, "pnl_pct": 0.0044, "realised_pnl": 310.0, "trades": 2}]
```

### `GET /api/v1/performance?range=all`
```json
{"range": "all", "start_equity": 100000.0, "end_equity": 101650.0, "net_deposits": 0.0,
 "total_pnl": 1650.0, "total_return": 0.0165, "realised_pnl": 1400.0, "trades": 23,
 "win_rate": 0.57, "avg_win": 210.0, "avg_loss": 140.0, "profit_factor": 1.9,
 "expectancy": 61.0, "best_trade": 620.0, "worst_trade": -330.0, "max_drawdown": 0.031,
 "sharpe": 1.4, "sortino": 2.1, "days": 19,
 "exposure": [{"symbol": "AAPL", "market_value": 12000.0, "pct_of_equity": 0.118}],
 "as_of": "2026-12-20T10:00:00Z"}
```
`profit_factor`, `sharpe`, `sortino`, `best_trade`, `worst_trade`, `start_equity`,
`end_equity` may be `null` (not enough data).

### `GET /api/v1/activity?limit=50&after_id=<int>`
Newest first. Poll with the highest `id` seen as `after_id` to get only new entries.
`kind`: `signal|order|blocked|pause|resume|kill|breaker|reconciliation|error`;
`level`: `info|warning|critical`.
```json
[{"id": 42, "at": "2026-12-20T09:59:00Z", "kind": "blocked", "level": "warning",
  "message": "Blocked BUY 300 TSLA: order value 120,000.00 exceeds 25,000.00", "symbol": "TSLA"}]
```

### `GET /api/v1/risk`
Limits, `orders_last_minute`, `orders_today`, `gross_exposure`, `circuit_breaker`
(`tripped`, `reason`, `daily_loss_pct`, `drawdown_pct`, …) and `recent_rejections`.
`overnight_gap_loss` (money) and `overnight_gap_loss_pct` (share of equity) are what the
current holdings would lose if every one opened `overnight_gap_drop` (0.2) lower: stops
cannot sell while the market is shut. A scenario only; no limit uses it.

### `GET /api/v1/status` new fields
`reconciliation_ok` (`true|false|null`) and `reconciliation_issues` (list of strings).

### Controls (control token)
`POST /api/v1/control/pause` with optional `{"reason": "…"}`: stop placing new orders; open
positions and their stops stay in place. Returns `/status`. Survives a server restart.
`POST /api/v1/control/kill` with `{"confirm": "KILL", "reason": "…"}`: pause and close
every position. `POST /api/v1/control/resume` also clears a breaker trip or kill.

## Funding (v1.1)

Rules and setup: `docs/funding.md`. Money is sent as **decimal strings**, never floats.
Errors from funding calls return `{"detail": "...", "code": "..."}`; show `detail`.

* `GET /api/v1/funding` (read): `currency`, `provider` (`simulated|manual`), `manual_url`
  (open this after confirming a manual transfer), `transfers_enabled`,
  `available_to_withdraw`, `pending_deposits`, `pending_withdrawals`, `net_deposited`,
  `withdrawn_today`, `limits`, `accounts: [{account_id, label, last4, withdrawals_allowed_from}]`.
  `404` = funding not set up.
* `GET /api/v1/funding/transfers?limit=50` (read): `[{transfer_id, direction, amount, currency,
  bank_account_id, status, created_at, updated_at, confirm_by, provider, failure_reason,
  settled_by, matched_activity_id}]`. `settled_by` is `manual|auto|null`; `auto` means the
  server matched it to the broker's cash activity (`matched_activity_id`). Cash the broker
  shows that nobody requested appears with `provider` and `bank_account_id` = `"external"`.
  `status`: `awaiting_confirmation|submitted|settled|failed|cancelled|expired`.
* `POST /api/v1/funding/transfers` (**funding token**): body
  `{"direction": "withdrawal", "amount": "250.00", "bank_account_id": "ba_…",
  "idempotency_key": "<uuid generated once per user action>"}` → `201`
  `{"transfer": {...}, "challenge": "…"}`.
* `POST /api/v1/funding/transfers/{id}/confirm` (**funding token**): after biometric and the
  user typing the amount again: `{"challenge": "…", "amount": "250.00"}` → transfer.
  `403 confirmation_mismatch` on a wrong amount; 5 wrong tries cancel it.
* `POST /api/v1/funding/transfers/{id}/cancel` (**funding token**).

## Device pairing (v1.2)

Pair each phone once instead of copying shared tokens. On the server run
`trading-ai pair --name "Pixel 9" --scopes read,control` (scopes: `read`, `control`,
`funding`); it prints a QR code holding
`tradingai://pair?u=<TRADING_API_PUBLIC_URL>&c=<one-time code>&p=<sha256 pins>`.
The code expires in minutes and works once. `p` (default: ISRG Root X1 + X2, override
with `TRADING_API_PIN_SET`) are the certificate pins the app must enforce for that URL.

* `POST /api/v1/pair` (**no bearer token**; rate limited): `{"code": "…"}` → `201`
  `{"device_id", "name", "scopes": [...], "token"}`. Store `token` in the Keystore; it is
  shown once. Use it as the bearer token for every call; one device token replaces the
  read, control and funding tokens, limited to its scopes. `401` bad or expired code.
* `GET /api/v1/devices` (read): `[{device_id, name, scopes, created_at, last_seen_at,
  current}]`; `current` is true for the calling device.
* `DELETE /api/v1/devices/{device_id}` → `204`. A device may revoke itself; revoking
  another device needs the `control` scope. A revoked token gets `401` at once.

Legacy env tokens keep working (the server logs a deprecation warning) until removed.
`/status.controls_enabled` is true when any legacy token or paired device has `control`.

## Trade explanations (v1.3)

Contract details: `/mnt/project-files/api/explanations-contract.md` (fields, rules, example).

* `explanation_id` (nullable string) is on every `/trades` item and on `/activity` items of
  kind `order`. Show a "Why?" button only when it is non-null.
* `GET /api/v1/trades/{trade_id}/explanation` (read): why the trade was opened and how it
  ended (`exit` filled).
* `GET /api/v1/orders/{explanation_id}/explanation` (read): why an order was placed
  (`exit` is null).
* `404 {"detail": "no explanation"}` for unknown ids or trades from before explanations were
  saved: show "No explanation saved for this trade".

## Real-time push (v1.3)

Paired devices only (a legacy shared token gets `400`). Uses Web Push (RFC 8291) via a
UnifiedPush distributor on the phone, no Firebase. Read scope.

* `PUT /api/v1/devices/me/push` `{"endpoint": "https://…", "p256dh": "…", "auth": "…",
  "min_level": "info|warning|critical"}` → `{device_id, min_level, vapid_public_key}`.
  Replaces any earlier subscription for this device.
* `DELETE /api/v1/devices/me/push` → stop pushes to this phone.
* `POST /api/v1/devices/me/push/test` → `202 {"delivered": true|false}`.

Revoking a device stops its pushes at once. Polling `/activity` stays the fallback.

## Statements and exports (v1.3)

Read scope; `404` when the server has no database. Files are for downloading or sharing,
not parsing in the app.

* `GET /api/v1/statements` → `[{month, label, first_day, last_day}]`, newest first.
* `GET /api/v1/statements/{month}?format=csv|html` (`month` = `yyyy-mm`): the monthly
  statement (opening/closing equity, deposits, P&L, fees, trades).
* `GET /api/v1/exports/realised?tax_year=2026-27&rules=uk|fifo&format=csv|html`: realised
  gains for a tax year (`uk`: HMRC share matching, `tax_year` like `2026-27`; `fifo`:
  calendar year like `2026`; default: the current year). For information only, not tax advice.
* `GET /api/v1/exports/{kind}`: raw table export as CSV (`orders`, `fills`, `trades`, …),
  streamed. Unknown `kind` → `404`.

## Bounded strategy controls (v1.3)

The phone can lower the trading limits set in the server's `.env`, never raise them above
it. Tightening applies at once; loosening is scheduled after `loosen_delay_minutes`
(default 60, `TRADING_CONTROLS_LOOSEN_DELAY_MINUTES`) and can be cancelled until then.
`404` when the server has no database. Every change is in the audit log.

* `GET /api/v1/controls/limits` (read) → `{limits: [{field, label, unit: money|ratio|count,
  description, ceiling, value, pending: {value, effective_at, requested_by} | null}],
  loosen_delay_minutes}`.
* `POST /api/v1/controls/limits` (control) `{"changes": {field: value}}` →
  `{changes: [{field, old, new, state: applied|pending|unchanged, effective_at}], limits}`.
  Above the ceiling, unknown field or bad value → `422`.
* `DELETE /api/v1/controls/limits/pending/{field}` (control) → cancel a pending loosen;
  `404` when nothing is pending.

`GET /api/v1/risk` shows the effective (lowered) limits.

## Multi-account view (v1.4)

Additive: an old app that never sends `?book=` sees exactly what it saw before. A *book* is
one account's history in the server's database (`alpaca:<account id>`, `paper:<name>`).
Several engines (for example Alpaca paper and Alpaca live) writing to one database give
several books. `404` when the server has no database.

* `GET /api/v1/accounts` (read) → `{default_book, books: [{book, label, broker, mode:
  paper|live|unknown, currency, equity, cash, buying_power, unrealised_pnl, open_positions,
  updated_at, running, stale, is_default}], consolidated: [{currency, equity, cash,
  unrealised_pnl, open_positions, books, stale_books, updated_at}], as_of}`.
  `default_book` is this engine's own book. Throwaway `run:` books are hidden, except the
  engine's own. `consolidated` has one entry per currency (never summed across
  currencies); its `updated_at` is the oldest member's, so a total is never shown as
  fresher than its stalest part. `stale` = no balance snapshot in the last 15 minutes.
* `?book=<book>` on `GET /equity`, `/pnl/daily`, `/performance`, `/trades` and `/positions`:
  report on that book instead of the engine's own. `?book=all` = every listed book
  together (majority currency). Unknown book → `404`.
  - For another book, `/positions` and the `exposure` in `/performance` come from that
    book's last engine sync (stored), not the live broker; `stop_loss`/`take_profit` are
    `null`.
  - `?book=all` equity carries each book's last balance forward; a book that starts later
    counts as a deposit in `/pnl/daily` and `/performance`, not as profit.

## Strategy promotion (v1.4)

Each strategy moves research → shadow → paper → live-small → live-full, one step at a
time, through gates on its own record plus an approval from the phone. A strategy that
breaks its stage's rules is demoted automatically (and an alert is pushed). `404` when the
server has no database.

* `GET /api/v1/strategies` (read) → `{strategies: [{id, name, kind, stage, stage_label,
  entered_at, next_stage, capital_cap, gates_passed, gates_total, configured, request}]}`.
* `GET /api/v1/strategies/attribution` (read) → P&L by strategy, symbol and direction.
* `GET /api/v1/strategies/{id}/gates` (read) → each gate: `{name, label, value, required,
  comparison: gte|lte, unit, passed, note}`.
* `GET /api/v1/strategies/{id}/history` (read) → stage changes, newest first.
* `POST /api/v1/strategies/{id}/promotion/request` (control) → a pending request
  (`409` with `X-Error-Code: gates_not_met` when the gates don't pass).
* `POST /api/v1/strategies/{id}/promotion/approve` (control) `{"request_id", "to_stage"}`:
  the typed-back `to_stage` is the step-up confirmation (`409 confirm_mismatch` /
  `stale_request`). The app asks for biometrics first, and a typed word for live stages.
* `POST /api/v1/strategies/{id}/promotion/reject` (control) `{"request_id", "to_stage", "reason"}`.
* `POST /api/v1/strategies/{id}/demote` (control) `{"to_stage"?, "reason"?}`.

Errors are `{"detail": "<plain words>"}` with an `X-Error-Code` header.

## Execution quality (v1.4)

Only when smart execution is on (`TRADING_EXEC_MODE=smart`) and the server has a database;
otherwise `404`. Read scope.

* `GET /api/v1/execution/fills?limit=100&symbol=` → one row per child fill: `{created_at,
  parent_client_id, child_client_id, symbol, side, kind: limit|market, slice_no, quantity,
  price, commission, arrival_mid, spread_bps, slippage_bps, slice_slippage_bps, cost_usd,
  latency_s, quote_source}` (slippage vs the arrival mid; positive = cost).
* `GET /api/v1/execution/summary?days=30` → `{days, fills, orders, notional,
  avg_slippage_bps, avg_slice_slippage_bps, avg_spread_bps, limit_fill_share, cost_usd,
  commission}`.

## Safety rails (v1.5)

All additive; apps must treat them as optional.

* `GET /status` adds `drawdown_from_high` (fraction below the account's highest equity, or
  `null` when unknown), `drawdown_floor` (0.20) and `floor_blocked`. While `floor_blocked`
  is true new trades stay blocked whatever is pressed: Resume does not lift it.
* `GET /positions` adds `broker_stop`: true when a stop order for that position is resting
  at the broker (Alpaca, one day at a time), so it still works if the engine's computer is
  asleep. False when there is none or it is unknown. Always false for another `?book=`.

Both are cached for up to a minute.

## Interest and the fund mix

Also additive.

* `GET /pnl/daily` rows and `GET /performance` carry `interest`, earned on idle cash. It is in
  the equity but never in `pnl` or `total_pnl`.
* `GET /performance` counts the fund mix's sales apart, as `sleeve_trades` and
  `sleeve_realised_pnl`; the other trade figures leave them out.
* `GET /positions` adds `sleeve`: true when the monthly fund mix bought that holding.

## Against cash and a share fund

### `GET /api/v1/forward`

Read scope; needs a database (404 without one). "Is the engine making more than cash or a share
fund would, in pounds?" It follows the forward record: the engine's orders written down before
the outcome, filled at the next open with modelled costs. It is not the account's balance. Idle
cash earns interest on both sides: a US T-bill fund's return for the engine, Bank Rate for cash.

`status` is `no_record`, `untrusted` (the stored history was altered, so no figures), `too_early`
(under `min_days` market days), `no_trades`, `unclear`, `ahead` or `behind`. Show `headline` and
`detail` as they are. `ahead` and `behind` need `proof_days` days and a gap beyond the noise.
Returns are fractions (0.01 = 1%) in pounds since `first`. `comparisons` are `cash` (Bank Rate),
`fund` (S&P 500) and `mix` (fund plus cash with the engine's worst fall); `fund` is shown but
does not decide the status.

```json
{
  "status": "too_early", "headline": "Too early to tell", "detail": "12 of the 40 market days needed.",
  "days": 12, "min_days": 40, "proof_days": 252, "trades": 3, "missed": 0, "late": 0,
  "chain_ok": true, "first": "2027-01-04", "last": "2027-01-20", "sources": ["yfinance"],
  "comparisons": [
    {"key": "cash", "label": "Cash at Bank Rate", "engine": 0.001, "other": 0.0018,
     "gap_low": null, "gap_high": null, "state": "too_early", "sentence": "Too early to say."}
  ],
  "points": [{"day": "2027-01-04", "engine": 0.0, "cash": 0.0, "fund": 0.0, "mix": 0.0}],
  "as_of": "2027-01-20T22:00:00Z"
}
```

## What needs attention

### `GET /api/v1/notices`
Read scope. Plain words for the home screen; the app shows them as they are.
```json
{"notices": [{"key": "backup_prices", "level": "warning",
              "title": "Price source trouble: SPY", "detail": "..."}],
 "real_money": {"locked": true, "reasons": ["Only 12 of the 252 trading days needed."]},
 "as_of": "2026-12-24T03:00:00Z"}
```
`key` is `missing_prices`, `backup_prices`, `drift` or `unchecked`. `real_money` is
null if the proof could not be checked. Like `/forward`, the route needs the database (404 without it).

## Open questions

- How tokens are issued (a CLI command such as `trading-ai mobile-token` is the simplest).
- Whether to add certificate pinning in the app once the server's certificate is settled.
