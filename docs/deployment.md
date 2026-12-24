# Private deployment

Run the trading engine and the private phone API on one always-on machine
(home server, mini PC, or a small VPS), reachable **only** from your own
devices over Tailscale. Nothing is exposed to the internet or your Wi-Fi.

```
 Android app ──HTTPS──▶ tailscale serve (:443, tailnet only)
                              │
                              ▼
                     127.0.0.1:8765  engine + phone API ──▶ broker (Alpaca / paper)
                              │
                              ▼
                     data/trading.db ──nightly──▶ data/backups/  ──(you)──▶ off-site copy
```

Two ways to run it; pick one:

| | Option A: Docker Compose | Option B: systemd + venv |
|---|---|---|
| Best for | Linux server with Docker | Linux without Docker, Raspberry Pi |
| Restarts on crash/reboot | `restart: unless-stopped` | `Restart=always` |
| Nightly backups | `backup` container | `trading-ai-backup.timer` |
| Nightly strategy study | host cron, see below | `trading-ai-research.timer` |
| Sandboxing | read-only root, no capabilities, non-root | `ProtectSystem=strict`, no capabilities, non-root |

Docker Desktop on Mac or Windows works only with **host networking** switched
on (Settings › Resources › Network). The API deliberately refuses connections
that don't come from loopback or Tailscale, so Docker's usual port mapping
can't be used.

## 1. Prepare `.env`

```bash
git clone https://github.com/devalfie/trading-ai.git && cd trading-ai
cp .env.example .env
chmod 600 .env
```

Generate the three phone tokens. Each one unlocks a different level, so keep
them different and only enter on the phone the ones you need:

| Variable | Unlocks | Generate |
|---|---|---|
| `TRADING_API_TOKEN` | read-only: balances, positions, trades, charts | `trading-ai mobile-token` |
| `TRADING_API_CONTROL_TOKEN` | pause, resume, kill switch | `trading-ai mobile-token --control` |
| `TRADING_API_FUNDING_TOKEN` | deposit/withdraw requests | `trading-ai mobile-token --funding` |

No Python on the host yet? Any 43-character random string works:
`python3 -c "import secrets; print(secrets.token_urlsafe(32))"`.

Then set what the engine should trade. These are read by
`deploy/run-engine.sh` (used by both options):

```dotenv
TRADING_AI_SYMBOLS=AAPL,MSFT,NVDA
TRADING_AI_TIMEFRAME=1d            # 15m | 1h | 4h | 1d
TRADING_AI_BROKER=paper            # paper | alpaca
TRADING_AI_MODE=paper              # paper | live
TRADING_AI_PAPER_BOOK=main         # persistent paper account; "none" = fresh each start
TRADING_AI_TRADE=true              # false = signals only, no orders
```

### `.env` checklist

- [ ] Three tokens set, all different, ≥ 32 characters.
- [ ] `TRADING_API_HOST=127.0.0.1` (default). Don't use `0.0.0.0`; the API refuses it.
- [ ] Alpaca: `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`, and `ALPACA_BASE_URL`
      (`https://paper-api.alpaca.markets` for paper).
- [ ] Real money only: `TRADING_AI_BROKER=alpaca`, `TRADING_AI_MODE=live`,
      `ALPACA_BASE_URL=https://api.alpaca.markets`, and
      `TRADING_AI_CONFIRM_LIVE=I_UNDERSTAND_REAL_MONEY`. Without that last line
      the engine refuses to start unattended.
- [ ] Hard limits reviewed (`TRADING_LIMIT_*`, see `docs/private-api.md`) and
      funding caps (`TRADING_FUNDING_*`, see `docs/funding.md`).
- [ ] Phone alerts (recommended): install the ntfy app, subscribe to a long
      random topic (e.g. output of `trading-ai mobile-token`), set
      `TRADING_NOTIFY_NTFY_TOPIC` to it. Fills, blocked orders, breaker trips,
      kills, funding and reconciliation alerts then reach the phone. Self-hosted
      ntfy: `TRADING_NOTIFY_NTFY_URL` and `TRADING_NOTIFY_NTFY_TOKEN`
      (see `docs/security.md`).
- [ ] Brute-force lockout and write rate limits are on by default; tune with
      `TRADING_API_LOCKOUT_*` / `TRADING_API_WRITE_*` only if you need to.
- [ ] systemd only: no `# comments` after values on the same line.
- [ ] `.env` is **never** committed. The repo is public. `.gitignore` covers it.

Check it:

```bash
make deploy-check        # or: python3 deploy/check_env.py .env
```

## 2a. Option A: Docker Compose

```bash
make deploy-up           # = deploy-check + docker compose up -d --build
make deploy-status       # both containers "Up", engine "(healthy)"
make deploy-logs
```

What runs:

- **engine**: `trading-ai run --with-api` on the host's `127.0.0.1:8765`.
  Data in `./data` (SQLite `trading.db`: trades, orders, balances, funding
  ledger, audit log), logs in `./logs`, models in `./models`.
- **backup**: takes a backup every night at 02:30 UTC
  (`TRADING_AI_BACKUP_AT=HH:MM` to change) into `./data/backups`.

The image runs as UID/GID 1000 so files in `./data` belong to you. If your
`id -u` isn't 1000, put `APP_UID=…` and `APP_GID=…` in `.env` before building.

The image includes the `alpaca`, `api` and `postgres` extras. For the deep
learning models add torch:
`docker compose build --build-arg EXTRAS=alpaca,api,postgres,torch`.

### Postgres instead of SQLite (optional)

SQLite is fine for one engine. If you want Postgres:

```dotenv
POSTGRES_PASSWORD=<long random string>
TRADING_AI_DATABASE_URL=postgresql+psycopg://trading:<same password>@127.0.0.1:5432/trading_ai
```

```bash
docker compose --profile postgres up -d
```

Postgres listens on the host's loopback only. Backups switch to `pg_dump`
automatically.

## 2b. Option B: systemd + venv

```bash
sudo useradd --system --home /opt/trading-ai --shell /usr/sbin/nologin trading
sudo git clone https://github.com/devalfie/trading-ai.git /opt/trading-ai
cd /opt/trading-ai
sudo python3 -m venv .venv
sudo .venv/bin/pip install ".[alpaca,api]"        # add ,postgres if you use it
sudo cp /path/to/your/.env .env
sudo mkdir -p data logs models
sudo chown -R trading:trading data logs models .env && sudo chmod 600 .env
sudo -u trading .venv/bin/python deploy/check_env.py .env

sudo cp deploy/trading-ai.service deploy/trading-ai-backup.service \
        deploy/trading-ai-backup.timer deploy/trading-ai-research.service \
        deploy/trading-ai-research.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now trading-ai.service trading-ai-backup.timer \
        trading-ai-research.timer
systemctl status trading-ai
journalctl -u trading-ai -f
```

### Nightly strategy study

`trading-ai-research.timer` runs `python -m trading_ai.research.nightly` at
03:30 UTC. It replays every strategy through the live engine on fresh daily
bars, writes `data/research/nightly/<date>.json` and a `research_runs` row in
the trading database, and sends one line to your phone through ntfy (when
`TRADING_NOTIFY_NTFY_TOPIC` is set). It never trades and changes no settings.

It needs real market data, so set `TRADING_AI_DATA_PROVIDER=alpaca` (with your
Alpaca keys) or `yfinance` in `.env`. On the synthetic provider the summary is
marked "not evidence". Run it once by hand with
`sudo systemctl start trading-ai-research` and read the result with
`journalctl -u trading-ai-research`.

Docker Compose has no scheduler, so on Option A add a host cron entry instead:

```
30 3 * * *  cd /opt/trading-ai && docker compose run --rm --entrypoint python engine -m trading_ai.research.nightly
```

Different paths or user? `sudo systemctl edit trading-ai` and override
`User=`, `WorkingDirectory=`, `EnvironmentFile=`, `ExecStart=` and
`ReadWritePaths=`.

## 3. Reach it from the phone: Tailscale

1. Install Tailscale on the server and on the phone, sign in to the same
   tailnet. In the admin console, enable **MagicDNS** and **HTTPS certificates**.
2. On the server, once:

   ```bash
   sudo tailscale serve --bg 8765
   tailscale serve status        # shows https://<machine>.<tailnet>.ts.net
   ```

   The setting survives reboots. It proxies HTTPS on the tailnet to
   `127.0.0.1:8765`; nothing is opened to the internet. **Never use
   `tailscale funnel`** — that publishes the API to the whole internet.
3. In the app, set the server URL to `https://<machine>.<tailnet>.ts.net`
   and enter the tokens.
4. Optional, recommended: a Tailscale ACL that lets only your phone reach
   the server on port 443.

Check from another tailnet device:

```bash
curl https://<machine>.<tailnet>.ts.net/healthz            # {"status":"ok"}
curl -H "Authorization: Bearer $TRADING_API_TOKEN" \
     https://<machine>.<tailnet>.ts.net/api/v1/account
```

## 4. Backups

- **What**: the whole database (SQLite online backup, consistent while the
  engine writes; or `pg_dump`). gzipped, `chmod 600`, with a `.sha256`.
- **When**: nightly 02:30 UTC; also before every `make deploy-upgrade`.
- **Kept**: newest per day for 7 days + newest per ISO week for 4 weeks
  (`TRADING_AI_BACKUP_DAILY`, `TRADING_AI_BACKUP_WEEKLY`).
- **Where**: `data/backups/`, on the same disk. **Copy them somewhere else**
  too, or a dead disk takes the backups with it. For example, a nightly
  `rsync -a data/backups/ other-machine:trading-backups/` over Tailscale, or
  `restic`/`rclone` to encrypted cloud storage. Backups contain your full
  trading and funding history: keep copies encrypted and private.
- **Check**: `make backup-verify` decompresses the newest backup, checks its
  checksum and integrity, and prints row counts. Do this monthly; restoring is
  in `docs/runbook.md`.

## 5. Upgrading

```bash
make deploy-upgrade     # backup → git pull --ff-only → rebuild → restart
```

systemd:

```bash
sudo systemctl start trading-ai-backup         # backup first
cd /opt/trading-ai && sudo git pull --ff-only
sudo .venv/bin/pip install ".[alpaca,api]"
sudo systemctl restart trading-ai
```

Stopping or restarting is graceful (SIGTERM): the engine saves its history
and leaves open positions alone. A persistent paper book (`TRADING_AI_PAPER_BOOK`)
and real broker accounts carry on where they left off. Database schema changes
are migrated on start; the pre-upgrade backup is your way back.

## What is (and isn't) exposed

| Port | Bound to | Who can reach it |
|---|---|---|
| 8765 (phone API) | 127.0.0.1 | this machine; your tailnet through `tailscale serve` |
| 443 (`tailscale serve`) | Tailscale interface | your tailnet devices only |
| 5432 (Postgres, optional) | 127.0.0.1 | this machine only |

The API also checks every caller's address (loopback or Tailscale only) before
it looks at the token, locks out an address after repeated wrong tokens, and
rate-limits write routes per token. Details: `docs/security.md`.
