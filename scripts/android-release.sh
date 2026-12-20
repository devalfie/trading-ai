#!/usr/bin/env bash
# scripts/android-release.sh: build, verify and (optionally) publish a signed release of the
# Android app. The signing key NEVER goes in this repository (it is public).
#
#   scripts/android-release.sh --init         # once: create the release key outside the repo
#   scripts/android-release.sh                # build + verify -> android/dist/
#   scripts/android-release.sh --publish      # same, then create the GitHub release (needs gh)
#   scripts/android-release.sh --print-cert   # show the key's SHA-256 (for developer verification)
#
# Key location: $TAI_SIGNING_DIR (default ~/.trading-ai). Files:
#   android-release.jks                 the key (PKCS12). BACK IT UP OFFLINE. Losing it means
#                                       the phone can't update; you'd have to uninstall + reinstall.
#   android-signing.properties          passwords + alias, chmod 600, read by Gradle.
# The app updates itself only from releases signed by this same key (see docs/android.md).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ANDROID="$ROOT/android"
REPO="devalfie/trading-ai"
DIR="${TAI_SIGNING_DIR:-$HOME/.trading-ai}"
KEYSTORE="$DIR/android-release.jks"
PROPS="${TAI_SIGNING_PROPERTIES:-$DIR/android-signing.properties}"
ALIAS="trading-ai"

die() { echo "error: $*" >&2; exit 1; }

inside_repo() {
  case "$(cd "$(dirname "$1")" 2>/dev/null && pwd)/" in "$ROOT"/*) return 0 ;; *) return 1 ;; esac
}

prop() { sed -n "s/^$1=//p" "$PROPS" | head -n1; }

apksigner_bin() {
  local sdk="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-}}"
  if [[ -z "$sdk" && -f "$ANDROID/local.properties" ]]; then
    sdk="$(sed -n 's/^sdk.dir=//p' "$ANDROID/local.properties")"
  fi
  local bin
  bin="$(ls -d "$sdk"/build-tools/*/apksigner 2>/dev/null | sort -V | tail -n1 || true)"
  [[ -x "$bin" ]] || die "apksigner not found; set ANDROID_HOME to your Android SDK"
  echo "$bin"
}

cert_sha256() { # keystore cert fingerprint, lowercase hex without colons
  keytool -list -v -keystore "$KEYSTORE" -storetype PKCS12 -alias "$(prop keyAlias)" \
    -storepass:env TAI_STOREPASS 2>/dev/null |
    sed -n 's/^[[:space:]]*SHA256:[[:space:]]*//p' | tr -d ':' | tr 'A-F' 'a-f'
}

init_key() {
  command -v keytool >/dev/null || die "keytool not found (install a JDK)"
  [[ -e "$KEYSTORE" ]] && die "$KEYSTORE already exists; refusing to overwrite a release key"
  mkdir -p "$DIR" && chmod 700 "$DIR"
  inside_repo "$KEYSTORE" && die "the key directory must be outside the repository"
  local pass
  pass="$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 32)"
  [[ ${#pass} -ge 24 ]] || die "couldn't generate a password"
  TAI_STOREPASS="$pass" keytool -genkeypair -keystore "$KEYSTORE" -storetype PKCS12 \
    -alias "$ALIAS" -keyalg RSA -keysize 4096 -validity 10000 \
    -dname "CN=Trading AI private app" -storepass:env TAI_STOREPASS -keypass:env TAI_STOREPASS
  chmod 600 "$KEYSTORE"
  umask 077
  cat > "$PROPS" <<PROPS
# Read by android/app/build.gradle.kts. Keep this file and the keystore out of git.
storeFile=$KEYSTORE
storePassword=$pass
keyAlias=$ALIAS
keyPassword=$pass
PROPS
  chmod 600 "$PROPS"
  echo "Created $KEYSTORE and $PROPS"
  TAI_STOREPASS="$pass" print_cert
  cat <<'NOTE'

Next:
  1. Back up the keystore AND the properties file somewhere offline (password manager,
     encrypted USB). Without them you can never ship an update to the installed app.
  2. Register the package name and this SHA-256 for Android developer verification
     (docs/android.md, "Developer verification").
NOTE
}

print_cert() {
  [[ -f "$PROPS" ]] || die "no $PROPS; run --init first"
  KEYSTORE="$(prop storeFile)"
  export TAI_STOREPASS="${TAI_STOREPASS:-$(prop storePassword)}"
  local sha
  sha="$(cert_sha256)"
  [[ -n "$sha" ]] || die "couldn't read the certificate from $KEYSTORE"
  echo "Package:      com.devalfie.tradingai"
  echo "Cert SHA-256: $sha"
  echo "Colon form:   $(echo "$sha" | tr 'a-f' 'A-F' | sed 's/../&:/g; s/:$//')"
}

build_release() {
  [[ -f "$PROPS" ]] || die "no signing key; run: scripts/android-release.sh --init"
  KEYSTORE="$(prop storeFile)"
  inside_repo "$KEYSTORE" && die "the keystore is inside the repository; move it out"
  export TAI_STOREPASS="$(prop storePassword)"
  local gradle_cmd="gradle"
  [[ -x "$ANDROID/gradlew" ]] && gradle_cmd="./gradlew"
  (cd "$ANDROID" && TAI_SIGNING_PROPERTIES="$PROPS" $gradle_cmd -q :app:testDebugUnitTest :app:assembleRelease)

  local name code apk
  name="$(sed -n 's/^[[:space:]]*versionName = "\(.*\)"/\1/p' "$ANDROID/app/build.gradle.kts")"
  code="$(sed -n 's/^[[:space:]]*versionCode = \([0-9]*\)/\1/p' "$ANDROID/app/build.gradle.kts")"
  [[ -n "$name" && -n "$code" ]] || die "couldn't read versionName/versionCode"
  apk="$ANDROID/app/build/outputs/apk/release/app-release.apk"
  [[ -f "$apk" ]] || die "release APK not found at $apk"

  # Verify the signature and that it is OUR key, not a debug key.
  local signer want got
  signer="$(apksigner_bin)"
  "$signer" verify --min-sdk-version 30 "$apk" || die "apksigner rejected the APK"
  got="$("$signer" verify --print-certs "$apk" | sed -n 's/^Signer #1 certificate SHA-256 digest: //p' | head -n1)"
  want="$(cert_sha256)"
  [[ -n "$got" && "$got" == "$want" ]] || die "APK is signed with $got, expected the release key $want"

  local out="$ANDROID/dist" file sha size tag url
  mkdir -p "$out"
  file="trading-ai-viewer-$name.apk"
  cp "$apk" "$out/$file"
  sha="$(sha256sum "$out/$file" | cut -d' ' -f1)"
  size="$(stat -c %s "$out/$file" 2>/dev/null || stat -f %z "$out/$file")"
  tag="android-v$name"
  url="https://github.com/$REPO/releases/download/$tag/$file"
  python3 - "$out/android-update.json" "$code" "$name" "$url" "$sha" "$size" "$want" <<'PY'
import json, sys
path, code, name, url, sha, size, cert = sys.argv[1:]
json.dump({
    "package": "com.devalfie.tradingai", "version_code": int(code), "version_name": name,
    "apk_url": url, "apk_sha256": sha, "apk_size": int(size), "cert_sha256": cert,
    "min_sdk": 30, "notes": "",
}, open(path, "w"), indent=2)
PY
  echo "Built and verified $out/$file"
  echo "  version $name ($code), sha256 $sha"
  echo "  signed by $want"
  echo "  manifest $out/android-update.json"
  RELEASE_TAG="$tag"; RELEASE_FILE="$out/$file"; RELEASE_MANIFEST="$out/android-update.json"; RELEASE_NAME="$name"
}

publish() {
  command -v gh >/dev/null || die "gh (GitHub CLI) not found; upload android/dist/* to a release named $RELEASE_TAG by hand"
  gh release view "$RELEASE_TAG" --repo "$REPO" >/dev/null 2>&1 && die "release $RELEASE_TAG already exists; bump versionCode/versionName"
  gh release create "$RELEASE_TAG" "$RELEASE_FILE" "$RELEASE_MANIFEST" --repo "$REPO" \
    --title "Android app $RELEASE_NAME" \
    --notes "Signed release of the private Android viewer. Installed copies update themselves from here; Obtainium users: track this repo with the android-v tag filter."
  echo "Published $RELEASE_TAG"
}

case "${1:-}" in
  --init) init_key ;;
  --print-cert) print_cert ;;
  --publish) build_release; publish ;;
  "") build_release ;;
  -h|--help) sed -n '2,16p' "$0" ;;
  *) die "unknown option $1 (see --help)" ;;
esac
