# Trading AI — private Android app

A private Android app (Kotlin, Jetpack Compose) for the trading-ai server: see the account,
charts, performance, risk and live activity, pause or stop the engine, and deposit or
withdraw money. It talks only to your own server over HTTPS (ideally over Tailscale).

## Pairing (v0.3, recommended)

On the server run `trading-ai pair --name "My phone" --scopes read,control` (add `funding`
to allow transfers) and scan the QR code with the phone's camera: it opens a
`tradingai://pair` link in the app. The app shows the server's host and asks before it spends
the one-time code. You can also type the address and the code printed under the QR. The phone
gets its own token (Keystore-encrypted), limited to its scopes and revocable from
**Settings → Paired devices** or `trading-ai devices revoke`. For `*.ts.net` hosts the app
pins the Let's Encrypt root certificates sent in the QR code.

Transfers show how they were settled: matched automatically to the broker's cash activity,
or marked settled by the operator. Cash the broker shows that nobody requested in the app is
listed as "Outside the app".

Without control rights the app says it can only view, and shows no pause button or kill
switch. Dollar accounts also show equity, cash and total P&L in pounds, at the server's latest
exchange rate.

## Three tokens, three powers (shared tokens, still supported)

| Token | Server variable | What the app can do with it |
|---|---|---|
| Read (required) | `TRADING_API_TOKEN` | View everything. Nothing can be changed. |
| Control (optional) | `TRADING_API_CONTROL_TOKEN` | Pause, resume, kill switch. |
| Funding (optional) | `TRADING_API_FUNDING_TOKEN` | Request and confirm deposits and withdrawals. |

Each token is encrypted under its **own** Android Keystore key and is only sent on the calls
that need it. Leave the optional ones out and the controls / Deposit and Withdraw buttons
don't appear. Add, replace or remove them later in **Settings**.

## What's in v0.2

- **Overview:** equity, today's and this week's P&L, cash, drawdown; **equity chart** with
  1D / 1W / 1M / 3M / 1Y / All ranges; **performance** card (return excluding deposits, win
  rate, profit factor, Sharpe, Sortino, best/worst trade, exposure); **risk** card (circuit
  breaker, daily loss and drawdown against their limits, order counts, recently blocked orders).
- **Banner** at the top when the engine is paused, halted by risk limits, the circuit breaker
  has tripped, or broker and app records disagree (reconciliation).
- **Positions** show the stop loss and take profit the engine actually enforces.
- **History:** closed trades, and **daily P&L** (deposits and withdrawals excluded).
- **Activity:** live feed of signals, orders, blocked orders, pauses, breaker trips. Polls every
  15 seconds while the app is open, fetching only new entries (`after_id`).
- **Engine controls** (control token): Pause (one tap + confirm, so it's fast in an emergency),
  Resume (biometric), **Kill switch** (type `KILL`, then biometric).
- **Money** (funding token): available to withdraw, pending transfers, limits, saved bank
  accounts, transfer history with cancel. **Deposit / withdraw flow:** enter amount and
  account → server request with a fresh idempotency key → fingerprint/face/PIN → type the
  amount again → confirm with the server's challenge. Cancelling at any step cancels the
  request on the server. With the `manual` provider the app then opens the broker's page
  (only `https://` links). New bank accounts can't receive withdrawals until their
  cooling-off time has passed.
- **Hidden when unavailable:** charts/performance/daily P&L disappear when the server runs
  without a database (404); the Money tab disappears when funding isn't set up.
- **Offline:** the last good data is cached, encrypted with its own Keystore key, and shown
  with its timestamp when the server can't be reached. Pull down to refresh.
- **Kept from v0.1:** unlock with fingerprint, face or PIN on every open; data wiped from
  memory when the app leaves the screen; screenshots and recent-apps preview blocked
  (`FLAG_SECURE`); HTTPS only; no backups of tokens or cache.
- **Demo mode** covers every screen, including pause/kill and a practice transfer flow, on
  made-up data.

Contract: [`docs/mobile-api.md`](../docs/mobile-api.md) (v1.1 + Funding).

## Install and update (1.0)

Signed releases are published as `android-v*` GitHub releases; the app checks for them daily
and installs only updates signed with the same key. First-install checklist, Obtainium,
developer verification and how to cut a signed release: [`docs/android.md`](../docs/android.md).

## Build

Open the `android/` folder in Android Studio (Ladybug or newer) and run the `app`
configuration, or from a terminal with the Android SDK installed:

```sh
cd android
echo "sdk.dir=$ANDROID_HOME" > local.properties   # if Android Studio hasn't made it
./gradlew :app:assembleDebug     # APK in app/build/outputs/apk/debug/
./gradlew :app:testDebugUnitTest   # unit tests + Robolectric UI tests of every screen
```

Requires Android 11 (API 30) or newer on the phone.

## Known gaps

- Builds with AGP 8.13 / Kotlin 2.2 / Gradle 8.14. AGP 9 changes how the Kotlin plugin is
  applied, so upgrade deliberately.
- Release builds are signed with your own key (`RELEASE-APP.bat`, see `docs/android.md`). Never commit keystores.
- No push notifications yet (the server-side ntfy alerts cover this for now).
- No certificate pinning; rely on Tailscale's HTTPS certificate.
