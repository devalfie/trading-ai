# Disaster recovery

The nightly backup (`scripts/backup.py`, 02:30 UTC, see `docs/deployment.md`)
is only worth something if it restores. The **DR drill** proves that once a
month, automatically, without touching the live database.

## What the drill does

`python scripts/dr_drill.py run` (or `trading-ai db drill`):

1. Takes the newest backup in `TRADING_AI_BACKUP_DIR` and fails if it is older
   than `TRADING_AI_DRILL_MAX_AGE_HOURS` (default 26 h: last night's backup).
2. Checks its SHA-256 and that the archive reads (`backup.py verify`).
3. Restores it into a **scratch copy**: a temporary SQLite file, or a
   temporary Postgres database `trading_ai_drill_<stamp>_<rand>` that is
   dropped afterwards. The live database is never written.
4. Opens the copy with the current code, so any pending schema migration runs
   on real data first, and checks the invariants: schema version, audit-log
   hash chain, each book's activity chain, funding ledger sums to zero, every
   order has a unique client id, fills never exceed the order.
5. Compares append-only tables (orders, fills, trades, audit log, funding
   ledger and transfers) with live: the backup must never have *more* rows.
6. Writes `data/backups/drills/drill-<stamp>.json` and `drills/last.json`
   (read by `/metrics`) and sends one ntfy line: "DR drill passed — Restored
   trading-…sqlite.gz (1.2 h old) in 0.4 s; 11/11 checks OK" (low priority), or
   "DR drill FAILED" with the failing checks (high priority).

It exits 1 on any failure. Two numbers to watch on the dashboard:
- **RPO** (how much data you could lose) ≈ `backup_age_seconds`, at most a day.
- **RTO** (how long a restore takes) ≈ `restore_seconds`, plus restarting the engine.

## Scheduling it

Monthly, after the nightly backup. Pick one:

**systemd** (`/etc/systemd/system/trading-ai-drill.service` + `.timer`):

```ini
[Unit]
Description=trading-ai monthly disaster-recovery drill
[Service]
Type=oneshot
User=trading
WorkingDirectory=/opt/trading-ai
EnvironmentFile=/opt/trading-ai/.env
ExecStart=/opt/trading-ai/.venv/bin/python scripts/dr_drill.py run
```

```ini
[Unit]
Description=Run the trading-ai DR drill on the 1st of each month
[Timer]
OnCalendar=*-*-01 03:30:00 UTC
Persistent=true
[Install]
WantedBy=timers.target
```

`sudo systemctl enable --now trading-ai-drill.timer`

**Docker**: a sidecar running `python /app/scripts/dr_drill.py schedule --day 1 --at 03:30`
with the same volumes and env as the backup sidecar.

Postgres: the scratch database is created on the live server, so the database
user needs `CREATEDB`, or set `TRADING_AI_DRILL_SCRATCH_URL` to another server.

## When the drill fails

| Failing check | Likely cause | Do this |
|---|---|---|
| backup found / backup fresh | nightly backup stopped | `journalctl -u trading-ai-backup` or the backup sidecar log; run `python scripts/backup.py create` |
| backup verified | file damaged (disk, copy) | `python scripts/backup.py verify <older file>`; check disk health; keep the off-site copy current |
| restored and opened | restore or migration error | read the error; a migration bug blocks upgrades too, so fix before the next release |
| audit chain / event chains | rows changed after writing, in the backup | run `trading-ai audit verify` on live; if live is also broken, compare with older backups to find when |
| funding ledger / order ids / fills | data corruption or a bug | `trading-ai db check` on live; report to the engine thread with the row ids |
| not ahead of live | live lost rows, or the backup came from another database | **stop trading**; compare counts with `trading-ai db status`; restore if live lost data |

## Real recovery (the live database is lost or corrupt)

1. Stop the engine (`systemctl stop trading-ai` / `docker compose stop engine`).
2. `python scripts/backup.py list`; pick the newest backup whose drill passed
   (or run `python scripts/dr_drill.py run --backup <file> --max-age-hours 9999`
   on candidates first).
3. `python scripts/backup.py restore <file> --yes` (SQLite keeps the old file as
   `trading.db.pre-restore-<stamp>`).
4. `trading-ai db check` and `trading-ai audit verify`.
5. Start the engine. On start the reconciler compares positions with the
   broker and pauses on any mismatch (orders filled after the backup show up
   there). Check the phone, accept or fix the positions, then resume.
