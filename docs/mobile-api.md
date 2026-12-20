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

### `GET /api/v1/status` new fields
`reconciliation_ok` (`true|false|null`) and `reconciliation_issues` (list of strings).

### Controls (control token)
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
  bank_account_id, status, created_at, updated_at, confirm_by, provider, failure_reason}]`.
  `status`: `awaiting_confirmation|submitted|settled|failed|cancelled|expired`.
* `POST /api/v1/funding/transfers` (**funding token**): body
  `{"direction": "withdrawal", "amount": "250.00", "bank_account_id": "ba_…",
  "idempotency_key": "<uuid generated once per user action>"}` → `201`
  `{"transfer": {...}, "challenge": "…"}`.
* `POST /api/v1/funding/transfers/{id}/confirm` (**funding token**): after biometric and the
  user typing the amount again: `{"challenge": "…", "amount": "250.00"}` → transfer.
  `403 confirmation_mismatch` on a wrong amount; 5 wrong tries cancel it.
* `POST /api/v1/funding/transfers/{id}/cancel` (**funding token**).

## Open questions

- How tokens are issued (a CLI command such as `trading-ai mobile-token` is the simplest).
- Whether to add certificate pinning in the app once the server's certificate is settled.
