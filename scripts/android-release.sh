#!/usr/bin/env bash
# scripts/android-release.sh [--init | --publish | --print-cert | --skip-tests]
# The signed release of the Android app; all of it is in android_release.py.
exec python3 "$(cd "$(dirname "$0")" && pwd)/android_release.py" "$@"
