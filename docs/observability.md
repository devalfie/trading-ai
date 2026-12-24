# Observability: metrics, logs, dashboards

Phase 3 stream O. Everything here is optional and private: nothing leaves your
box unless you point a Prometheus or log shipper at it.

## Metrics (`GET /metrics`)

Prometheus text format, served by the phone API process (same port,
`TRADING_API_PORT`, default 8765).

Who may scrape:
- **loopback** (Prometheus / Grafana Agent on the same machine): no token;
- anyone else needs `Authorization: Bearer $TRADING_METRICS_TOKEN`
  (or `TRADING_METRICS_TOKEN_FILE`). The API's private-network allow-list runs
  first, so the token only ever lets a Tailscale peer in.

| Series | Meaning |
|---|---|
| `trading_ai_engine_alive` | 1 while the loop heartbeat is fresh (same rule as `/healthz`) |
| `trading_ai_heartbeat_age_seconds` | seconds since the last cycle |
| `trading_ai_engine_paused`, `_risk_halted`, `_running`, `_paper_mode` | engine flags |
| `trading_ai_equity`, `trading_ai_daily_pnl`, `trading_ai_open_positions` | account (cached 10 s so scrapes don't hit the broker's rate limit) |
| `trading_ai_circuit_breaker_tripped`, `trading_ai_drawdown_pct`, `trading_ai_daily_loss_pct` | breaker state |
| `trading_ai_reconciliation_mismatch` | 1 when our records disagree with the broker |
| `trading_ai_cycles_total`, `trading_ai_last_cycle_timestamp_seconds`, `trading_ai_cycle_duration_seconds` | loop progress |
| `trading_ai_orders_total{side,status}`, `trading_ai_activity_total{kind}` | order updates and activity feed entries |
| `trading_ai_http_requests_total{method,route,status}`, `trading_ai_http_request_duration_seconds` | API traffic (route templates, so label count stays small) |
| `trading_ai_backups`, `trading_ai_backup_last_timestamp_seconds` | nightly backups in `TRADING_AI_BACKUP_DIR` |
| `trading_ai_dr_drill_success`, `_last_success_timestamp_seconds`, `_restore_seconds`, `_backup_age_seconds` | last disaster-recovery drill (see `docs/disaster-recovery.md`) |
| `trading_ai_build_info{version}` | running version |

No new dependency: `trading_ai.observability.metrics` renders the format itself.

## Dashboards and alerts

- `observability/prometheus.yml`: scrape config for one box.
- `observability/alerts.yml`: loop stalled, API down, breaker tripped,
  reconciliation mismatch, paused > 2 h, order rejections, API errors / slow,
  backup missing > 30 h, DR drill failed or overdue (35 days).
- `observability/grafana/trading-ai.json`: import in Grafana (Dashboards →
  Import), pick your Prometheus data source.

Route alerts to the same ntfy topic the engine uses so they reach the phone
(Grafana contact point type "ntfy", or an Alertmanager webhook to ntfy).

## JSON logs

Set `TRADING_AI_LOG_JSON=1` and every log line (console and `--log-file`)
becomes one flat JSON object:

```json
{"ts":"2026-12-20T11:02:03.123456Z","level":"INFO","msg":"submitted","logger":"trading_ai.engine.decision_engine","func":"_submit","line":412,"cycle_id":"cyc-1f2e…","order_id":"…","client_id":"tai-…"}
```

Context ids come from `log_context(...)`: `cycle_id` per trading cycle,
`order_id` / `client_id` / `symbol` around order handling, `request_id` per
API request (also returned as the `X-Request-ID` header, so a phone error can
be found in the server log). Exceptions add `exc` and `traceback` on the same
line. With journald: `journalctl -u trading-ai -o cat | jq 'select(.cycle_id=="cyc-…")'`.

## Database checks

```
trading-ai db status          # schema version, row counts, newest record
trading-ai db check           # hash chains, ledger balance, order ids, fills (exit 1 on failure)
trading-ai db drill           # monthly DR drill, see docs/disaster-recovery.md
```

## Postgres test suite

`tests/pg` runs storage, migrations, the engine lease, hash chains, the whole
e2e flow and the DR drill against a real Postgres server. It is skipped unless
`TRADING_AI_TEST_PG_URL` is set:

```
uv pip install -r requirements/postgres.lock
eval "$(tests/pg/local_pg.sh start)"     # throwaway cluster on port 55432
python -m pytest tests/pg
tests/pg/local_pg.sh stop
```

## Appliance health: stopped trading and a stopped forward record

`python -m trading_ai.runtime.health` (and the daily "still alive" message) also warns when:

- **trading**: the newest run's account is paused or halted. It stays in the
  daily message until you resume.
- **forward record**: three or more trading days have closed since the last day
  written to the forward record. Days missed cannot be filled in later.

Separately, a daily decision is skipped, and retried until the close, when the
price feed has no bar for the latest session. Deciding on the previous day's
prices would trade something that was never tested.

## Backup price source

With `ALPACA_API_KEY` and `ALPACA_SECRET_KEY` set, and Yahoo as the price
source, Alpaca's free IEX feed stands in when Yahoo fails or lacks the latest
day. It is used only if its recent closes are within 1% of the last ones Yahoo
gave; otherwise the engine does not decide. Your phone is told when it starts
and stops being used. Without keys there is no second source: none that needs no
key was found fit to use.
