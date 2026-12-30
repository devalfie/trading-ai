# Runbook

What to do when something happens. Commands assume the repo directory
(`cd trading-ai`, or `/opt/trading-ai` for systemd). Setup is in
`docs/deployment.md`.

From the server, API calls go to `http://127.0.0.1:8765`. Load the tokens
into your shell first (they are not printed):

```bash
set -a; . ./.env; set +a
API=http://127.0.0.1:8765/api/v1
R="Authorization: Bearer $TRADING_API_TOKEN"
C="Authorization: Bearer $TRADING_API_CONTROL_TOKEN"
```

## Quick reference

| I want to… | Phone | Server |
|---|---|---|
| See if it's alive | app loads | `make deploy-status` · `systemctl status trading-ai` |
| Stop new trades, keep positions | Pause | `curl -X POST -H "$C" $API/control/pause` |
| Allow trading again | Resume | `curl -X POST -H "$C" $API/control/resume` |
| Close **everything** now | Kill switch (type KILL + biometric) | `curl -X POST -H "$C" -H 'Content-Type: application/json' -d '{"confirm":"KILL"}' $API/control/kill` |
| Status / why paused | Status screen | `curl -H "$R" $API/status` |
| Risk usage, breaker | Risk screen | `curl -H "$R" $API/risk` |
| Recent events | Activity | `curl -H "$R" "$API/activity?limit=50"` |
| Get alerts on the phone | ntfy app, subscribed to your topic | set `TRADING_NOTIFY_NTFY_TOPIC` in `.env`, restart |

## Start, stop, restart

| | Docker | systemd |
|---|---|---|
| Start | `make deploy-up` | `sudo systemctl start trading-ai` |
| Stop | `make deploy-down` | `sudo systemctl stop trading-ai` |
| Restart | `make deploy-restart` | `sudo systemctl restart trading-ai` |
| Logs | `make deploy-logs` | `journalctl -u trading-ai -f` |

Stopping is graceful: the engine saves its history and **leaves positions
open**. Stopping is not a way to get flat; use the kill switch for that. If you get
"KILL SWITCH: still holding positions", keep the engine running: it retries until
"Kill switch finished" arrives. To be sure, close them at the broker yourself. If the
broker holds positions while the engine is off, nothing manages their
stop-loss/take-profit until it is back.

**It keeps restarting.** Look at the last 100 log lines. Usual causes: a bad
`.env` (run `make deploy-check`), an Alpaca key problem, a full disk
(`df -h`). systemd gives up after 5 failures in 10 minutes
(`systemctl reset-failed trading-ai` once fixed); Docker keeps trying.

**Health check is red but the process runs.** `/healthz` must answer on
`127.0.0.1:8765`. If `TRADING_API_PORT` was changed, it's read from `.env`,
so restart after changing it. `/readyz` returning 503 means the broker
connection is down (Alpaca outage or bad keys); the engine keeps retrying.

**`/healthz` says "database unusable".** The database broke while the engine was
running. If the file is damaged, new trades are paused and stops are still
checked from memory: read the next section **before** restarting. If instead the
database server could not be reached for 30 seconds, the engine has given up its lock
on the account and no longer checks stops between price bars: restart it once the
server is back (the Windows supervisor does that by itself).

## The database is damaged

The engine refuses to start (*Not trading: the trading database is damaged or missing*)
and sends one phone alert every 6 hours until it is fixed. It never replaces
the file or starts a fresh account on top of it. While it is off **nothing
checks your stops**; with a real broker, look at the open positions there.

1. Stop the engine or the Windows app, so nothing has the file open.
2. Restore the newest good backup (next sections). The damaged file is kept as
   `data/trading.db.pre-restore-<time>`.
3. Start it again and compare positions with the broker.

*Missing* means the file is gone although backups of it exist, so this is not a
first run. Restore the newest backup in the same way.

*Can't be used* instead means the file or server could not be
opened, read or written: check the disk is not full, and that Postgres is
running if you use it. The engine starts by itself once that is fixed.

To give up the old account and start a new one, move `data/trading.db` and any
`trading.db-wal` / `trading.db-shm` to another folder, then run
`trading-ai db new`. The backups are kept.

## Circuit breaker tripped

The phone shows *paused: circuit breaker* (and an alert if ntfy is set).
The engine tripped because a daily-loss or drawdown limit was hit
(`TRADING_LIMIT_DAILY_LOSS_LIMIT_PCT`, `TRADING_LIMIT_MAX_DRAWDOWN_PCT`).
Positions are still open; only new orders are blocked.

1. `curl -H "$R" $API/risk`: which limit, at what equity.
2. Check the trades and activity that led to it. Look for a bad price feed,
   a runaway signal, or a real market move.
3. Decide: leave it paused until tomorrow, flatten with the kill switch, or
   resume. **Resume re-bases the limits at current equity**: the loss so far
   is accepted and the limits protect from here on.

## Reconciliation mismatch

The engine paused itself with *reconciliation*: the broker's positions
differed from what the engine recorded for two cycles in a row, so a fill
happened that the engine didn't see (manual trade on the broker's site,
missed event, partial fill).

1. `curl -H "$R" $API/status` → `reconciliation_issues` lists symbol and
   quantities.
2. Compare with the broker's website. The broker is the source of truth.
3. If the broker is right (it nearly always is): resume. Resuming accepts the
   broker's positions as correct.
4. If the broker shows something you didn't do: kill switch, then contact the
   broker and rotate the Alpaca keys.

## Settling manual transfers

With a real broker, deposits/withdrawals confirmed on the phone are only
**recorded**; you finish them on the broker's website. Then mark them:

```bash
trading-ai funding transfers                 # find the id, status "pending"
trading-ai funding settle <transfer_id>      # money arrived / left
trading-ai funding fail <transfer_id> --reason "bank rejected"
trading-ai funding audit                     # who did what, when
```

In Docker, run these inside the container:
`docker compose exec engine trading-ai funding transfers`.
Saved bank accounts: `trading-ai funding accounts`,
`funding add-account --label … --last4 1234`, `funding disable-account <id>`.
More in `docs/funding.md`.

## Backups

```bash
make backup            # take one now
make backup-list
make backup-verify     # newest; or BACKUP=trading-20261220T023000Z.sqlite.gz
```

Docker takes one every night at 02:30 UTC (`docker compose logs backup`);
systemd: `systemctl list-timers trading-ai-backup` and
`journalctl -u trading-ai-backup`.

**Backups stopped appearing.** Check the backup container/timer logs, free
disk space, and that `data/backups` is writable by UID 1000 (Docker) or the
`trading` user.

## Restoring a backup

Restoring replaces the whole database (trades, balances, funding ledger,
audit log) with the backup's contents. Everything after the backup is lost
from the database, though the broker still has the real orders and
reconciliation will flag differences on the next start.

Docker:

```bash
make backup-list
make restore BACKUP=trading-20261219T023000Z.sqlite.gz
```

systemd:

```bash
sudo systemctl stop trading-ai
sudo -u trading .venv/bin/python scripts/backup.py restore trading-20261219T023000Z.sqlite.gz --yes
sudo systemctl start trading-ai
```

What the restore does: verifies the checksum, decompresses to a temporary
file, runs an integrity check, keeps the current database as
`data/trading.db.pre-restore-<time>`, then swaps the backup in. It refuses if
the engine's API still answers (stop it first) or if anything fails a check;
the live database is untouched in that case. Postgres backups are restored
with `pg_restore --clean --single-transaction`.

After restarting, check `curl -H "$R" $API/account` and the trades list, and
expect a reconciliation note if positions changed since the backup.

**Practise it** every few months by restoring into a scratch file (the live
database is not touched; `--force` is needed because the engine is running):
`python3 scripts/backup.py --db sqlite:////tmp/restore-test.db restore latest --yes --force`,
then `sqlite3 /tmp/restore-test.db "select count(*) from trades"`.

## Rotating tokens

Do this if the phone is lost, a token may have leaked, or on a schedule.

1. Replace the token in `.env`:
   - systemd / package on the host:
     `sudo -u trading .venv/bin/trading-ai rotate-token TRADING_API_TOKEN --env-file .env`
     (or `TRADING_API_CONTROL_TOKEN` / `TRADING_API_FUNDING_TOKEN`). It rewrites
     `.env` atomically with mode 600 and prints the new value once.
   - Docker: `docker compose run --rm --entrypoint trading-ai engine mobile-token`
     (add `--control` or `--funding`), then paste the line into `.env` in
     place of the old one.
2. Restart: `make deploy-restart` or `sudo systemctl restart trading-ai`.
   The old token stops working at the restart.
3. Enter the new token in the app.

**Locked out from the phone?** After 10 wrong tokens in 10 minutes the API
blocks that caller for 15 minutes (`TRADING_API_LOCKOUT_*`). Behind
`tailscale serve` the caller is your Tailscale identity (the header Tailscale
adds), so other devices of yours on a different login are not affected. Fix
the token in the app first; restarting the engine clears the block if you
can't wait. Write routes are also rate
limited per token (`TRADING_API_WRITE_*`); a `429` means wait a minute.

Lost phone: rotate **all three**, remove the phone from your tailnet in the
Tailscale admin console, and check `trading-ai funding audit` for requests
you didn't make. Details: `docs/security.md`.

## Server compromised or disk dead

1. From another device: log in to the broker's website, close positions if
   needed, and revoke the API keys.
2. New machine: follow `docs/deployment.md` with **new** tokens and broker keys.
3. Restore the newest off-site backup (see above), start, check reconciliation.
