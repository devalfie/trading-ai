#!/usr/bin/env bash
# scripts/check.sh: the local quality gate. Run it before "ready to merge".
# GitHub runs the tests and the secrets scan too (ci.yml); this adds the rest.
#
#   scripts/check.sh             # standard gate (changed files linted, all tests)
#   scripts/check.sh --quick     # skip soak, SBOM and audit (fast pre-push loop)
#   scripts/check.sh --full      # lint and type-check the whole repo, longer soak
#   scripts/check.sh --notify    # send an ntfy alert if the gate fails (nightly)
#   scripts/check.sh --no-install  # use the current Python env as-is
#   scripts/check.sh --android   # also run the Android app's unit tests (needs SDK + gradle)
#
# Steps: secrets scan (gitleaks: history + working tree) → lockfiles current →
# ruff + mypy on changed Python files → unit, e2e and contract tests →
# OpenAPI snapshot drift → short soak → pip-audit on every lockfile →
# CycloneDX SBOM (build/sbom.json) → .env check if a .env exists.
# Exits non-zero if any step fails; prints a summary either way.
#
# Tools: uv (https://docs.astral.sh/uv/) runs pinned pip-audit / cyclonedx-py.
# gitleaks: uses one on PATH, else builds the pinned version with `go install`
# (checksum-verified by the Go module proxy), else runs its container image.
set -uo pipefail

GITLEAKS_VERSION="v8.30.1"
PIP_AUDIT_VERSION="2.10.1"
CYCLONEDX_VERSION="9.0.2"

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/trading-ai"
VENV="${CHECK_VENV:-$ROOT/.venv}"
BASE_REF="${CHECK_BASE:-origin/main}"

QUICK=0 FULL=0 NOTIFY=0 INSTALL=1 ANDROID=0
for arg in "$@"; do
  case $arg in
    --quick) QUICK=1 ;;
    --full) FULL=1 ;;
    --notify) NOTIFY=1 ;;
    --no-install) INSTALL=0 ;;
    --android) ANDROID=1 ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

if [[ -t 1 ]]; then B=$'\e[1m' G=$'\e[32m' R=$'\e[31m' Y=$'\e[33m' N=$'\e[0m'; else B= G= R= Y= N=; fi
declare -a RESULTS=()
FAILED=0
step() { echo; echo "${B}── $1${N}"; }
pass() { RESULTS+=("${G}PASS${N}  $1"); }
fail() { RESULTS+=("${R}FAIL${N}  $1"); FAILED=1; }
skip() { RESULTS+=("${Y}SKIP${N}  $1 ($2)"); }
warn() { RESULTS+=("${Y}WARN${N}  $1"); }
run() { local name=$1; shift; if "$@"; then pass "$name"; else fail "$name"; fi; }
have() { command -v "$1" >/dev/null 2>&1; }
export UV_NO_PROGRESS=1

# ── Python environment ─────────────────────────────────────────
if [[ $INSTALL == 1 ]]; then
  step "Python env ($VENV, from requirements/dev.lock)"
  if ! have uv; then echo "uv is required: https://docs.astral.sh/uv/" >&2; exit 2; fi
  [[ -x $VENV/bin/python ]] || uv venv -q "$VENV" || exit 2
  # Exact, hash-checked install of the lock, then the project itself.
  if ! VIRTUAL_ENV="$VENV" uv pip sync -q --require-hashes requirements/dev.lock \
     || ! VIRTUAL_ENV="$VENV" uv pip install -q --no-deps -e .; then
    echo "${R}could not install the locked environment${N}" >&2; exit 2
  fi
  PY="$VENV/bin/python"
else
  PY="${PYTHON:-python}"
fi
"$PY" -c "import trading_ai" || { echo "trading_ai is not importable with $PY" >&2; exit 2; }

# ── 1. secrets ────────────────────────────────────────────────
step "Secrets scan (gitleaks $GITLEAKS_VERSION)"
gitleaks_cmd() {
  if have gitleaks; then gitleaks "$@"; return; fi
  local bin="$CACHE/bin/gitleaks-$GITLEAKS_VERSION"
  if [[ ! -x $bin ]] && have go; then
    mkdir -p "$CACHE/bin"
    GOBIN="$CACHE/gobin" go install "github.com/zricethezav/gitleaks/v8@$GITLEAKS_VERSION" \
      && mv "$CACHE/gobin/gitleaks" "$bin"
  fi
  if [[ -x $bin ]]; then "$bin" "$@"; return; fi
  if have docker; then
    docker run --rm -v "$ROOT:/repo" -w /repo "ghcr.io/gitleaks/gitleaks:$GITLEAKS_VERSION" "$@"
    return
  fi
  echo "gitleaks not found: install it, Go, or Docker" >&2; return 127
}
scan_untracked() {  # new files not yet added to git
  local f ok=0
  while IFS= read -r f; do
    [[ -f $f ]] && { gitleaks_cmd dir --no-banner --redact --log-level warn "$f" || ok=1; }
  done < <(git ls-files --others --exclude-standard)
  return $ok
}
if gitleaks_cmd git --no-banner --redact --log-level warn . \
   && gitleaks_cmd git --no-banner --redact --log-level warn --pre-commit . \
   && gitleaks_cmd git --no-banner --redact --log-level warn --pre-commit --staged . \
   && scan_untracked; then
  pass "secrets (history, staged, unstaged and new files)"
else
  fail "secrets: see findings above; real secrets must be rotated, not just deleted"
fi

# ── 2. lockfiles ──────────────────────────────────────────────
step "Lockfiles match pyproject.toml"
check_locks() {
  local tmp; tmp=$(mktemp -d)
  cp requirements/*.lock "$tmp"/   # keep pins: only a dependency change moves them
  LOCK_DIR="$tmp" requirements/update.sh >/dev/null 2>"$tmp/err" || { cat "$tmp/err"; return 1; }
  local ok=0
  for f in requirements/*.lock; do
    if ! diff -q <(grep -v '^#' "$f") <(grep -v '^#' "$tmp/$(basename "$f")") >/dev/null; then
      echo "$f is out of date: run requirements/update.sh and commit"; ok=1
    fi
  done
  rm -rf "$tmp"; return $ok
}
run "lockfiles current" check_locks

# ── 3. lint + types ───────────────────────────────────────────
mapfile -t CHANGED < <(
  { git diff --name-only --diff-filter=ACMR "$(git merge-base HEAD "$BASE_REF" 2>/dev/null || echo HEAD)" -- '*.py'
    git diff --name-only --diff-filter=ACMR HEAD -- '*.py'
    git ls-files --others --exclude-standard -- '*.py'; } | sort -u | while read -r f; do [[ -f $f ]] && echo "$f"; done)
if [[ $FULL == 1 ]]; then
  step "Ruff + mypy (whole repo)"
  run "ruff (repo)" "$PY" -m ruff check src tests scripts
  # Old type errors in src/ are being cleared file by file: report them as a
  # warning (CHECK_MYPY_STRICT=1 makes them fail). Changed files stay strict,
  # so the debt can't grow.
  if out=$("$PY" -m mypy src 2>&1); then
    pass "mypy (src)"
  elif [[ ${CHECK_MYPY_STRICT:-0} == 1 ]]; then
    echo "$out"; fail "mypy (src)"
  else
    echo "$out" | tail -n 40
    warn "mypy (src): $(echo "$out" | grep -oE 'Found [0-9]+ errors? in [0-9]+ files?' || echo 'errors') (old debt; not failing the gate)"
  fi
  if [[ ${#CHANGED[@]} -gt 0 ]]; then
    run "mypy (changed files)" "$PY" -m mypy --follow-imports=silent "${CHANGED[@]}"
  fi
elif [[ ${#CHANGED[@]} -eq 0 ]]; then
  skip "ruff + mypy" "no Python files changed vs $BASE_REF"
else
  step "Ruff + mypy on ${#CHANGED[@]} changed file(s) vs $BASE_REF"
  printf '  %s\n' "${CHANGED[@]}"
  run "ruff (changed files)" "$PY" -m ruff check "${CHANGED[@]}"
  run "mypy (changed files)" "$PY" -m mypy --follow-imports=silent "${CHANGED[@]}"
fi

# ── 4. tests ──────────────────────────────────────────────────
step "Tests"
SUITES=(tests/unit tests/e2e)
[[ -d tests/contract ]] && SUITES+=(tests/contract)
[[ -d tests/parity ]] && SUITES+=(tests/parity)
# --full: the real `run --with-api` soak (tests/e2e/test_run_with_api.py) runs longer.
# and the backtest integrity checks also cover a baseline strategy.
[[ $FULL == 1 ]] && export TRADING_E2E_RUN_CYCLES="${TRADING_E2E_RUN_CYCLES:-300}" \
  TRADING_E2E_FULL_BACKTEST="${TRADING_E2E_FULL_BACKTEST:-1}"
run "pytest (${SUITES[*]})" "$PY" -m pytest -q -n auto --no-cov --disable-warnings -p no:cacheprovider "${SUITES[@]}"

if [[ -f scripts/export_openapi.py ]]; then
  step "OpenAPI + Android contract snapshots current"
  run "openapi snapshots" "$PY" scripts/export_openapi.py --check
fi

if [[ $ANDROID == 1 ]]; then
  step "Android unit tests (incl. contract snapshots)"
  if have gradle && { [[ -f android/local.properties ]] || [[ -n ${ANDROID_HOME:-} ]]; }; then
    run "android unit tests" bash -c "cd android && gradle -q testDebugUnitTest"
  else
    fail "android unit tests: needs gradle and an Android SDK (see memory/android docs)"
  fi
fi

if [[ $QUICK == 0 ]]; then
  step "Soak"
  cycles=300; [[ $FULL == 1 ]] && cycles=3000
  run "soak ($cycles cycles, shorts on)" "$PY" scripts/soak.py --cycles "$cycles" --allow-short \
    --restart-every 100 --seed "$(date +%j)"
fi

# ── 5. supply chain ───────────────────────────────────────────
if [[ $QUICK == 0 ]]; then
  step "pip-audit $PIP_AUDIT_VERSION (known vulnerabilities in every lockfile)"
  audit() {
    local ok=0
    for f in requirements/*.lock; do
      echo "  $f"
      uvx -q "pip-audit==$PIP_AUDIT_VERSION" -r "$f" --no-deps --disable-pip \
        --progress-spinner off 2> >(grep -v 'encouraged to fully hash\|pip-compile' >&2) || ok=1
    done
    return $ok
  }
  run "pip-audit" audit

  step "SBOM (CycloneDX $CYCLONEDX_VERSION) → build/sbom.json"
  mkdir -p build
  run "sbom (deploy profile)" uvx -q --from "cyclonedx-bom==$CYCLONEDX_VERSION" \
    cyclonedx-py requirements requirements/deploy.lock --of JSON -o build/sbom.json
fi

# ── 6. deployment config ──────────────────────────────────────
if [[ -f .env ]]; then
  step "Deployment .env (deploy/check_env.py)"
  run ".env check" "$PY" deploy/check_env.py .env
else
  skip ".env check" "no .env here"
fi

# ── summary ───────────────────────────────────────────────────
echo; echo "${B}Quality gate summary${N}"
printf '  %s\n' "${RESULTS[@]}"
if [[ $FAILED == 0 ]]; then echo "${G}${B}GATE PASSED${N}"; exit 0; fi
echo "${R}${B}GATE FAILED${N}"

if [[ $NOTIFY == 1 && -n ${TRADING_NOTIFY_NTFY_URL:-} && -n ${TRADING_NOTIFY_NTFY_TOPIC:-} ]]; then
  failed=$(printf '%s\n' "${RESULTS[@]}" | grep FAIL | sed 's/\x1b\[[0-9;]*m//g; s/^FAIL  //' | paste -sd ';' -)
  auth=(); [[ -n ${TRADING_NOTIFY_NTFY_TOKEN:-} ]] && auth=(-H "Authorization: Bearer $TRADING_NOTIFY_NTFY_TOKEN")
  curl -fsS -m 10 "${auth[@]+"${auth[@]}"}" -H "Title: trading-ai quality gate failed" \
    -H "Priority: high" -H "Tags: warning" \
    --data-binary "$(git rev-parse --short HEAD): $failed" \
    "${TRADING_NOTIFY_NTFY_URL%/}/$TRADING_NOTIFY_NTFY_TOPIC" >/dev/null \
    || echo "ntfy alert could not be sent" >&2
fi
exit 1
