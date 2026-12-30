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

## Your phone (optional)

The Android app shows the practice account on your phone. It is not in an app store, so it has to
be built and installed first. On the laptop, double-click `C:\trading-ai\RELEASE-APP.bat`, then
copy the `.apk` it makes to the phone and open it ([android.md](android.md) has the detail). The
phone needs a screen lock, or the app will not open.

1. Install [Tailscale](https://tailscale.com/download) on the laptop and the phone, and sign in to
   the same account on both. It is a private link between your own devices.
2. On the laptop, run `setup.ps1` again (see "Everyday" below). It saves the laptop's address and
   asks whether your Tailscale devices may reach the app service. Answer `Y`. If Tailscale asks you
   to turn on HTTPS certificates, follow the link it prints and run `setup.ps1` once more.
3. In an administrator PowerShell:

   ```powershell
   cd C:\trading-ai
   .venv\Scripts\trading-ai pair --name "My phone" --scopes read,control
   ```

   `control` lets the phone pause, resume and use the **kill switch**, which stops trading and
   closes what is held. Leave out `--scopes read,control` for a phone that can only look.

4. In the app, tap **Pair with a code**, then **Scan QR code**, and check the address it shows is
   your laptop before you tap **Pair**. The code works once, for 5 minutes.

`check.ps1` shows how many phones are paired and whether any can use the kill switch. To change
what a phone may do, revoke it and pair it again. Lost a phone? Run
`.venv\Scripts\trading-ai devices list`, then `devices revoke` with its id.

Never open a port on your router or firewall for this, and do not use `tailscale funnel`.

## Your first session: a checklist

Nobody has run this on a real laptop or phone yet, so go through it once, in order. Where a step
says `check.ps1`, run the command under "See what it is doing", in an administrator PowerShell.

| # | Do this | You should see | If not, tell us |
|---|---|---|---|
| 1 | Install (above). | It ends with a list and no `PROBLEM` lines. The dashboard opens with your password. | The last screenful of PowerShell text. |
| 2 | Build the app and pair the phone (above). Then in the app tap **Pause**, and **Resume**. | `check.ps1` says `WORKS` for "Phone app access" and "Phone kill switch". Pause and resume appear in the app's Activity tab. | The step that failed and what the phone or PowerShell said. |
| 3 | Send a test alert: run `setup.ps1` again, press Enter at each question, and answer `Y` when it asks about Tailscale. | "Trading laptop: Test alert" arrives in the ntfy app. Answer `Y` to "Did it arrive". | Whether PowerShell said the alert was sent. |
| 4 | Turn the laptop's Wi-Fi off (or unplug its network cable) for ten minutes. Run `check.ps1`. Then reconnect, wait five minutes and run it again. | Offline: the dashboard still opens, and "Price data" says `PROBLEM`. Reconnected: it says `WORKS` again, and you did not have to restart anything. | Both `check.ps1` lists. |
| 5 | In Tailscale on the laptop, turn on **Run unattended**. Restart the laptop and do not sign in. Wait five minutes, then refresh the phone app. | Fresh figures on the phone. After signing in, `check.ps1` says `WORKS` for "Starts by itself" and "Trading engine". | The `check.ps1` list, and what the phone showed before you signed in. |
| 6 | Next day, leave it alone until mid-morning, then run `check.ps1`. | A "Trading laptop is alive" alert after 8am. "Backup" says `WORKS`. "Forward record" says `WORKS` once the US market has had a full day since you installed (it is shut at weekends and on holidays). | The `check.ps1` list. |

**What to send us:** the text asked for above, plus the last 50 lines of
`C:\trading-ai\logs\appliance.log` and `logs\engine-console.log`:

```powershell
cd C:\trading-ai
Get-Content logs\appliance.log, logs\engine-console.log -Tail 50
```

Never send `.env`, your dashboard password, your ntfy topic or a pairing code. Read the lines
before sending them.

## What to expect

* The practice account holds **$100,000 of pretend dollars**. The dashboard adds a rough figure in
  pounds under the main numbers, with the date of the exchange rate. It disappears if no recent
  rate can be downloaded. Real money held in dollars would also go up and down with that rate.
* It watches Apple and Microsoft, once a day near the New York close (about 9pm UK time).
* **Days or weeks without a trade are normal.** It only buys when its confidence passes a set level.
* The built-in practice account pretends to keep spare cash in a US Treasury bill fund. Setting
  that up has a small pretend cost, so on the first day you may see a loss of about $20 with no
  shares held. With Alpaca keys this does not happen.
* The first market scan downloads a lot and can take hours. It does not affect trading.
* **Nothing protects your positions while the laptop is off.** Alpaca keeps each stop-loss only
  until the market closes that day, so keep the laptop on. A setting that leaves stops on whole
  shares in place for longer (`TRADING_ALPACA_LASTING_STOPS`) is off until it has been checked on
  a real paper account. Even then, part shares are not covered, and by Alpaca's rules a reverse
  split cancels the stop until the laptop is back.

## Everyday

| To do this | Run (from `C:\trading-ai`, in an administrator PowerShell) |
|---|---|
| Stop it | `powershell -ExecutionPolicy Bypass -File deploy\windows\stop.ps1` |
| Start it again | `powershell -ExecutionPolicy Bypass -File deploy\windows\start.ps1` |
| Change keys or alerts | `powershell -ExecutionPolicy Bypass -File deploy\windows\setup.ps1` |
| Check a newly connected Alpaca paper account (once, while the US market is open, before the engine has bought anything) | `powershell -ExecutionPolicy Bypass -File deploy\windows\check-alpaca.ps1` |
| Get the newest version | `powershell -ExecutionPolicy Bypass -File deploy\windows\update.ps1` |
| Remove it (keeps your data) | `powershell -ExecutionPolicy Bypass -File deploy\windows\uninstall.ps1` |

More detail, including a checklist for the laptop itself, is in [windows.md](windows.md).
