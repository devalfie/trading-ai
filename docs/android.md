# Android app: install, update and release

The private Android viewer lives in `android/`. Features and the API it uses are in
[`android/README.md`](../android/README.md) and [`mobile-api.md`](mobile-api.md). This page
covers getting it onto your phone, keeping it updated, and cutting a signed release.

## First-install checklist

Do these once, in order, on the phone you will use. Each step says how to tell it worked.

1. **Server is running and reachable over HTTPS.** Follow [`deployment.md`](deployment.md);
   put `tailscale serve` in front of `127.0.0.1:8765`. *Check:* on the phone (with Tailscale
   on), open `https://<your-box>.ts.net/healthz` in a browser and see `{"status":"ok"}`.
2. **Install the signed APK.** Download `trading-ai-viewer-<version>.apk` from the newest
   `android-v*` release on GitHub (or install it with Obtainium, below). Android asks to allow
   your browser (or Obtainium) to install apps once. *Check:* Settings → Apps → Trading AI
   shows the version you downloaded.
3. **Set a screen lock** (fingerprint, face or PIN). The app refuses to open without one.
   *Check:* the app shows "Trading AI is locked" and the system prompt appears.
4. **Pair by QR.** On the server: `trading-ai pair --name "My phone" --scopes read,control`
   (add `funding` if you want deposits and withdrawals from the phone). Scan the QR with the
   phone's camera; the app shows the server's host and asks before it uses the one-time code.
   *Check:* "Paired as My phone" appears, and `trading-ai devices list` shows the phone.
5. **Try it in a safe way first.** Look at Overview, Positions, History, Activity and Money.
   Tap **Pause**, confirm, then **Resume** (asks for biometrics). *Check:* the Activity tab
   lists both, and the server's audit log has them (`trading-ai audit verify`).
6. **Alerts.** Settings → Phone alerts on (allow notifications). For instant alerts install
   the **ntfy** app (F-Droid or Play), then turn on Instant alerts and tap "Send a test
   alert". *Check:* the test alert arrives within seconds; the lock screen shows no amounts.
   Without ntfy you still get alerts from the 15-minute background check.
   With alerts on, the phone also warns you if the engine has not answered for about half
   an hour, for example because the computer is off, asleep or off Tailscale.
7. **Widget and tile (optional).** Long-press the home screen → Widgets → Trading AI; Quick
   Settings → edit → add the Trading AI tile. *Check:* the widget hides amounts while the
   phone is locked.
8. **Updates.** Settings → "Check for updates daily" is on by default; tap "Check for updates
   now" once. *Check:* "Up to date" (or an update offer, see below).
9. **Write down where the recovery pieces are:** the server's `.env` and backups
   ([`deployment.md`](deployment.md)), and, if you build releases yourself, the release key
   backup (below). Losing the phone: `trading-ai devices revoke <id>` on the server.

## Updates

The app updates itself from this repository's GitHub releases:

- Once a day when you open it (switch off in Settings) or when you tap "Check for updates
  now", it reads `api.github.com` for the newest `android-v*` release and its
  `android-update.json`. Nothing about your account, server or trades is sent; GitHub sees
  only that a phone asked.
- It only offers versions **signed with the same key as the installed app**. After download it
  checks the file's SHA-256 and size against the manifest, that the package name and version
  match, and reads the APK's signing certificate again before handing it to Android's own
  installer, which asks you to confirm. A copy signed by anyone else is never installed.
- The first time, Android asks you to allow Trading AI to install apps ("Allow from this
  source"). That is a one-time system setting.
- Debug builds (the `*-debug.apk` files built in the cloud) are signed with a throwaway
  debug key, so they can't update to signed releases. Uninstall the debug build and install
  the signed release once by hand; it updates itself from then on.

### Obtainium (alternative)

[Obtainium](https://github.com/ImranR98/Obtainium) installs and updates apps straight from
GitHub releases. Add the app with source URL `https://github.com/devalfie/trading-ai`, then
in its settings set **Filter release titles/tags** to `^android-v` and **APK filter** to
`trading-ai-viewer-.*\.apk$`. Obtainium also refuses updates whose signature changed. If you
use Obtainium you can switch the in-app daily check off.

## Developer verification (Google, 2026-2027)

Google is rolling out *Android developer verification*: on certified Android phones, apps
from outside the Play Store will only install if their package name is registered to a
verified developer. It starts in Brazil, Indonesia, Singapore and Thailand on 30 September
2026 and is planned to extend worldwide in 2027. For a private app the free
**limited distribution** account fits: it allows sharing with up to 50 devices you authorise.

Register before it reaches your country, using the release key (not a debug key):

1. Create a limited distribution account in the Android Developer Console
   (see [developer.android.com/developer-verification](https://developer.android.com/developer-verification/guides/limited-distribution)).
2. Register package `com.devalfie.tradingai` with the certificate SHA-256 printed by
   `scripts/android-release.sh --print-cert`.
3. Authorise your phone by the QR/link handshake the console provides.

Until that is done, installs keep working everywhere the rule isn't in force yet.

## Cutting a signed release

On the Windows laptop:

1. Get the newest version: `update.ps1` ([windows-setup.md](windows-setup.md#afterwards)).
2. In `C:\trading-ai`, double-click **`RELEASE-APP.bat`** (not as administrator).
3. Say yes when Windows asks to install something. When it shows a GitHub code, copy it, press
   Enter and paste it into the page that opens. Type `y` to accept Google's Android licence.
4. Wait for "Published". The first time takes a while, uses a few GB of disk and slows the
   laptop down.
5. Copy the folder `.trading-ai` from your user folder to a USB stick or a password manager. It
   is your signing key: without it the app can never be updated, and nobody else may have it.
6. On the phone, open the `android-v*` link it printed and tap the `.apk`.

The release is public like the rest of this repository. The app in it holds no keys, addresses
or account details; those arrive when the phone is paired.

It refuses to publish a version that is not on GitHub's `main`, has hand edits, or is already
published. After the first time only steps 1, 2 and 4 are needed, and the phone finds the
new version by itself.

`RELEASE-APP.bat --build-only` makes `android\dist\trading-ai-viewer-<version>.apk` and
publishes nothing. On macOS or Linux use `scripts/android-release.sh`, which runs the same
script and publishes only when told to.

```sh
scripts/android-release.sh               # tests, signed build, signature check -> android/dist/
scripts/android-release.sh --publish     # same, then creates the android-v<version> GitHub release
scripts/android-release.sh --init        # only creates the key
scripts/android-release.sh --skip-tests  # build without running the app's tests
```

Before a later release, raise `versionCode` and `versionName` in
`android/app/build.gradle.kts`, or phones will not see it as an update.

- **Back up the keystore and the properties file offline** (password manager or encrypted
  USB). If they are lost, installed copies can never be updated: you would have to uninstall
  (losing the pairing) and install a release signed with a new key.
- The Gradle build reads the key from `TAI_SIGNING_PROPERTIES` (default
  `~/.trading-ai/android-signing.properties`) or from `TAI_SIGNING_STORE_FILE`,
  `TAI_SIGNING_STORE_PASSWORD`, `TAI_SIGNING_KEY_ALIAS`, `TAI_SIGNING_KEY_PASSWORD`. It refuses a
  keystore inside the repository, and `assembleRelease` fails without a key instead of making an
  unsigned APK. Signing uses APK Signature Scheme v2 and v3 (minimum Android 11).
- The script checks the built APK with `apksigner` and refuses to continue unless it is signed
  by your release key, then writes `android/dist/android-update.json` (version, download URL,
  SHA-256, size, certificate) next to the APK. `android/dist/` is git-ignored.
- `--publish` uses the GitHub CLI, which `RELEASE-APP.bat` installs and signs in. By hand:
  create a release named `android-v<version>` and attach both files from `android/dist/`.

## Trading limits from the phone

Overview → Engine controls → **Trading limits** lists the hard limits the engine checks
before every order: largest order, largest position, total exposure, orders per day and per
minute, the daily loss stop and the drawdown stop.

- **Lowering** a limit takes effect on the next order, with no fingerprint (like Pause, it
  must be quick in an emergency).
- **Raising** one needs your fingerprint, face or PIN and only takes effect after a waiting
  period (1 hour by default; `TRADING_CONTROLS_LOOSEN_DELAY_MINUTES`, never under 15). Until
  then the card shows "Rising to … in N min" with **Cancel the increase**. Lowering the same
  limit again also cancels it.
- **The server's `.env` sets the maximum** (`TRADING_LIMIT_*`). The phone can never go above
  it; raising a maximum needs the server's settings file and a restart.
- Every change is written to the audit log with the phone that made it
  (`trading-ai audit verify` checks the chain). Changes survive restarts.
- Viewing needs the read permission; changing needs the control permission.

## More than one account, and execution quality

- **Account switcher.** When the server's database holds more than one account (for example
  paper and live), the dashboard shows an **Account** button. It changes the balances, chart,
  P&L, positions and trades. "All accounts" appears when they share one currency. Controls,
  risk, money, alerts and the widget always stay on the engine's own account.
- **Execution quality** appears on Overview when the server runs smart execution: slippage,
  spread, share filled by limit orders and estimated cost over 30 days.
