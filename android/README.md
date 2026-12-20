# Trading AI — Android viewer (read-only)

A private Android app (Kotlin, Jetpack Compose) for looking at the trading-ai account:
balance and P&L, open positions, and closed trades. It **cannot** trade or move money.

## What's in v0.1

- **Unlock with fingerprint, face or the phone's PIN** every time the app is opened or comes
  back from the background. Data is cleared from memory when the app leaves the screen.
- **Screenshots and the recent-apps preview are blocked** (`FLAG_SECURE`).
- **Setup screen** for the server's HTTPS address and a read-only API token. The token is
  encrypted with a key held in the Android Keystore and excluded from backups.
- **Three tabs:** Overview (equity, today's P&L, cash, buying power, drawdown), Positions,
  Trades. Pull down to refresh.
- **Demo mode** with made-up numbers, because the server's API (see
  [`docs/mobile-api.md`](../docs/mobile-api.md)) doesn't exist yet.
- HTTPS only; plain HTTP is refused by the network security config.

## Build

Open the `android/` folder in Android Studio (Ladybug or newer) and run the `app`
configuration, or from a terminal with the Android SDK installed:

```sh
cd android
echo "sdk.dir=$ANDROID_HOME" > local.properties   # if Android Studio hasn't made it
./gradlew :app:assembleDebug     # APK in app/build/outputs/apk/debug/
./gradlew :app:testDebugUnitTest
```

Requires Android 11 (API 30) or newer on the phone.

## Known gaps / guesses

- Builds with AGP 8.13 / Kotlin 2.2 / Gradle 8.14 (debug APK and unit tests pass). Newer
  versions exist; AGP 9 changes how the Kotlin plugin is applied, so upgrade deliberately.
- The API contract is a proposal; the server side is being written separately.
- No release signing config yet: install debug builds or sign locally. Never commit keystores.
- No charts yet (equity curve is a likely next step once the server keeps history).
