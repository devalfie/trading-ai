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

## Open questions

- Where the server keeps trade history (today the engine holds it in memory only, so it is
  lost on restart; a small SQLite store would fix that).
- How tokens are issued (a CLI command such as `trading-ai mobile-token` is the simplest).
- Whether to add certificate pinning in the app once the server's certificate is settled.
