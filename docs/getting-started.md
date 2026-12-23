# Getting started on your Windows laptop

This runs the app with **practice money only**. Nothing here can spend real money, and nothing
here is financial advice. In our own tests the app has not beaten simply holding a share fund, so
treat it as something to watch, not a way to earn.

## Before you start

* Windows 10 or 11, plugged in, with internet. You need an administrator account.
* Optional: the free [ntfy](https://ntfy.sh) app on your phone, for alerts.
* Optional: free Alpaca *paper* keys. You can skip them and add them later.

## Install (one line)

1. Press Start, type `PowerShell`, right-click it and choose **Run as administrator**.
2. Paste this and press Enter:

   ```powershell
   irm https://raw.githubusercontent.com/devalfie/trading-ai/main/deploy/windows/bootstrap.ps1 | iex
   ```

3. Answer the questions. Pressing Enter skips the Alpaca keys and the two optional extras, and
   typing `skip` skips phone alerts.
4. **Write down the dashboard password it shows.**
5. It ends with a list. `WORKS` is good, `NOT YET` is something optional or not due yet, and
   `PROBLEM` needs attention.

You do not need `START.bat` or `.env.example`; those are for developers.

## See what it is doing

On the laptop, open <http://127.0.0.1:8050> in a browser and enter the dashboard password. It is
also saved in `C:\trading-ai\.env` as `TRADING_DASHBOARD_PASSWORD`.

To check it is healthy, in PowerShell:

```powershell
cd C:\trading-ai
powershell -ExecutionPolicy Bypass -File deploy\windows\check.ps1
```

## What to expect

* The practice account holds **$100,000 of pretend dollars**. The app does not show pounds. Divide
  by today's dollars-per-pound rate for a rough figure. Real money held in dollars would also go up
  and down with the exchange rate.
* It watches Apple and Microsoft, once a day near the New York close (about 9pm UK time).
* **Days or weeks without a trade are normal.** It only buys when its confidence passes a set level.
* The built-in practice account pretends to keep spare cash in a US Treasury bill fund. Setting
  that up has a small pretend cost, so on the first day you may see a loss of about $20 with no
  shares held. With Alpaca keys this does not happen.
* The first market scan downloads a lot and can take hours. It does not affect trading.

## Everyday

| To do this | Run (from `C:\trading-ai`, in an administrator PowerShell) |
|---|---|
| Stop it | `powershell -ExecutionPolicy Bypass -File deploy\windows\stop.ps1` |
| Start it again | `powershell -ExecutionPolicy Bypass -File deploy\windows\start.ps1` |
| Change keys or alerts | `powershell -ExecutionPolicy Bypass -File deploy\windows\setup.ps1` |
| Get the newest version | `powershell -ExecutionPolicy Bypass -File deploy\windows\update.ps1` |
| Remove it (keeps your data) | `powershell -ExecutionPolicy Bypass -File deploy\windows\uninstall.ps1` |

More detail, including a checklist for the laptop itself, is in [windows.md](windows.md).
