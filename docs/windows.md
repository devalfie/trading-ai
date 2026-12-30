# Running on an always-on Windows laptop

The laptop runs the **paper** engine by itself: it starts at boot, restarts after
a crash or hang, stays awake on mains power and backs itself up. No API key and
no AI service is needed. There is no setting that makes this setup trade real
money.

## Install

The one-step way is in [windows-setup.md](windows-setup.md).

You need Windows 10 or 11, [Python 3.11 to 3.13](https://www.python.org/downloads/)
(tick "Add python.exe to PATH"), [Git](https://git-scm.com/download/win) and, for
the phone, [Tailscale](https://tailscale.com/download/windows).

In PowerShell **run as administrator**:

```powershell
git clone https://github.com/devalfie/trading-ai C:\trading-ai
cd C:\trading-ai
powershell -ExecutionPolicy Bypass -File deploy\windows\install.ps1
```

The `data` and `logs` folders and `.env` are limited to your account and
administrators. If you create `.env` after installing, run the installer again.

This creates `.venv`, registers the scheduled task `TradingAI` (at boot, whether
or not anyone is logged on, no password stored), turns off sleep and hibernate on
mains power, makes closing the lid do nothing on mains, and starts the engine.

## Everyday commands

Run from `C:\trading-ai`, each as `powershell -ExecutionPolicy Bypass -File ...`
(`stop`, `start` and `uninstall` need an administrator window).

| Script | What it does |
|---|---|
| `deploy\windows\status.ps1` | Task state, whether the engine answers, health report |
| `deploy\windows\stop.ps1` | Clean stop, positions kept. Stays stopped after reboot |
| `deploy\windows\start.ps1` | Starts it again |
| `deploy\windows\check-alpaca.ps1` | Tries buying, stops and the emergency stop on an empty Alpaca paper account (about $15 of practice money). Needs an administrator window |
| `deploy\windows\uninstall.ps1` | Removes the task, keeps your data |

Logs are in `logs\`: `appliance.log` (restarts, health, backups), `engine.log`
and `engine-console.log`.

## Settings

Optional, in `.env` in the repository folder. Restart with `stop.ps1` then
`start.ps1` after a change.

| Variable | Default |
|---|---|
| `TRADING_AI_SYMBOLS` | `AAPL,MSFT` |
| `TRADING_AI_TIMEFRAME` | `1d` |
| `TRADING_AI_BROKER` | `paper` (`alpaca` means an Alpaca **paper** account) |
| `TRADING_AI_PAPER_BOOK` | `main` |
| `TRADING_AI_TRADE` | `true` (`false` records signals only) |
| `TRADING_NOTIFY_NTFY_TOPIC` | unset (set it to get phone alerts) |

The default is daily bars because every backtest and the forward record use
daily bars: the engine buys and sells on new signals once a day, shortly before
the New York close, and still checks stop-losses about every minute. Shorter
timeframes run, but nothing has tested how they perform.

With `TRADING_NOTIFY_NTFY_TOPIC` set, the phone is alerted when no price data
arrives at all, and when a held position has had no fresh price for 15 minutes
in market hours (its stop-loss cannot be checked then).

## Phone and dashboard

The API (port 8765) and dashboard (port 8050) listen on `127.0.0.1` only. Reach
them from your own devices through Tailscale HTTPS:

```powershell
tailscale serve --bg 8765
```

The dashboard password is `TRADING_DASHBOARD_PASSWORD` in `.env`; `setup.ps1` makes one. If you
installed with `install.ps1` only, add your own (12 characters or more) and restart.

Do not add a Windows Firewall rule and do not use `tailscale funnel`. The
setup check reports a problem if Funnel is on for the app or dashboard. To pair the
phone, follow "Your phone" in [getting-started.md](getting-started.md). Until a
phone is paired the supervisor uses a throwaway token, only so it can check that
the engine is alive.

In Tailscale's settings turn on "Run unattended", so it connects before anyone
logs in.

## What it watches

* **Crash:** restart after 5 s, doubling up to 5 minutes. An alert after three in a row.
* **Supervisor dies:** Task Scheduler starts it again within about a minute, and you get an
  alert. The same alert follows a power cut or a Windows restart.
* **Hang:** `/healthz` fails when the trading loop has not ticked for 15 minutes;
  after four failed checks the engine is killed and restarted.
* **Health**, every 5 minutes, written to `data\health.json`: free disk, free
  memory, battery, clock drift (against `time.windows.com`), database integrity,
  backup age. An alert when one gets worse. These alert only; they do not stop trading.
* **Market scan**, after each US close: every listed stock and ETF, into `data\universe`. The first
  run takes hours. `python scripts\market_scan.py show` prints the shortlist. The engine does not
  trade from it yet.
* **Forward record**, hourly attempts, one entry per trading day: the orders each strategy
  intends, written before the outcome. `python scripts\forward_report.py report` shows it.
  After each new day the appliance also saves it to `data\forward_report.md`, with a
  comparison in pounds (cash at Bank Rate, and a fund plus cash). Set
  `TRADING_UK_BANK_RATE` when the Bank of England changes the rate.
  Days before the laptop runs are recorded on GitHub; `setup.ps1` brings that
  record across on a new laptop (`deploy/forward/README.md`).
* **Backup**, daily, into `data\backups`, each followed by a restore into a
  scratch copy. A backup on the same disk does not survive losing the laptop, so
  set `TRADING_AI_BACKUP_COPY_DIR` in `.env` to a folder somewhere else (a USB
  drive, or a folder a cloud service syncs; it holds your trading history, so
  choose one only you can read). The newest backup is copied there and checked.
  You get an alert if the folder is missing.
* **Still alive**: one quiet message a day, after 8 in the morning. If it stops
  arriving, the laptop is off, offline or broken.
* **Outside check** (optional): the laptop cannot report its own silence. Set
  `TRADING_HEARTBEAT_URL` in `.env` to an https address from a "dead man's
  switch" service (healthchecks.io has a free plan). It is pinged every 5
  minutes while the engine answers, and the service emails you when pings stop.

## Laptop checklist

The automated tests run on a Windows server, which cannot show these. Check them
once on the real laptop:

1. Reboot and do not log in. After a few minutes the phone should connect.
2. Close the lid on mains power for an hour; `status.ps1` should still show it running.
3. Unplug: you should get a battery alert (needs the ntfy topic).
4. Turn Wi-Fi off for an hour and on again: it should resume without help.
5. Set Windows Update "active hours" so restarts happen while the market is shut.
6. If the maker's app has a battery charge limit, turn it on; the laptop is
   always plugged in.
