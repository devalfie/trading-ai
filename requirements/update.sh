#!/usr/bin/env bash
# Regenerate the hashed lockfiles from pyproject.toml. Run after changing
# dependencies, commit the result, then run scripts/check.sh.
#   requirements/update.sh            # keep current pins where still allowed
#   requirements/update.sh --upgrade  # move every pin to the newest allowed version
# One universal lock per install profile (Python 3.11-3.13, all platforms).
# Heavy optional extras (torch, rl, ...) are deliberately not locked here.
set -euo pipefail
cd "$(dirname "$0")/.."
command -v uv >/dev/null || { echo "needs uv: https://docs.astral.sh/uv/" >&2; exit 1; }
# deploy = what the Dockerfile installs by default (EXTRAS=alpaca,api,postgres).
for profile in base api postgres alpaca deploy dev; do
  case $profile in
    base)   extra=() ;;
    deploy) extra=(--extra alpaca --extra api --extra postgres) ;;
    *)      extra=(--extra "$profile") ;;
  esac
  uv pip compile pyproject.toml ${extra[@]+"${extra[@]}"} "$@" \
    --universal --python-version 3.11 --generate-hashes \
    --annotation-style line --quiet \
    --custom-compile-command "requirements/update.sh" \
    -o "${LOCK_DIR:-requirements}/$profile.lock"
  echo "${LOCK_DIR:-requirements}/$profile.lock: $(grep -c '==' "${LOCK_DIR:-requirements}/$profile.lock") packages"
done
