# Set up, update and check the Windows laptop

First time? Start with [getting-started.md](getting-started.md). How the appliance behaves once
it runs is in [windows.md](windows.md).

## Install

On the laptop, open **PowerShell with "Run as administrator"** and paste:

```powershell
irm https://raw.githubusercontent.com/devalfie/trading-ai/main/deploy/windows/bootstrap.ps1 | iex
```

It installs Git and Python if they are missing, downloads the project to
`C:\trading-ai`, sets it up and asks for:

1. **Alpaca paper keys** (optional). They must start with `PK`; keys for real
   money are refused. Without them a practice account is kept on the laptop.
2. **Phone alerts.** It shows a topic name to subscribe to in the free
   [ntfy](https://ntfy.sh) app, then sends a test alert.

It also offers two optional extras, and shows the **dashboard password** (open
<http://127.0.0.1:8050> on the laptop).

What you type is stored only in `C:\trading-ai\.env`, which only your account and
administrators can read. At the end it lists what works and what does not.

For the phone app also install [Tailscale](https://tailscale.com/download/windows),
sign in, and run `setup.ps1` again.

## Afterwards

Run from `C:\trading-ai`, each as `powershell -ExecutionPolicy Bypass -File ...`.
All but `check.ps1` need an administrator window.

| Script | What it does |
|---|---|
| `deploy\windows\check.ps1` | Says in plain words what works and what does not |
| `deploy\windows\setup.ps1` | Change keys or alerts; repairs the installation |
| `deploy\windows\update.ps1` | Newest version that passed its automated checks. Puts the old one back if it does not start |
| `deploy\windows\rollback.ps1` | Back to the version before the last update |

Install, update and rollback use exactly the library versions the tests run with
(`requirements/deploy.lock`). If those cannot be downloaded they stop and say so,
and `check.ps1` reports any library that differs.

If the newest version is still being checked, `update.ps1` takes the newest one that
passed, or says to try again later. `-Unchecked` skips that question.

An update takes a backup first. If it changed the database format, going back
also means restoring that backup: `rollback.ps1` says so and waits for
`-RestoreDatabase`.
