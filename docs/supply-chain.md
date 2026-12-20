# Supply chain and the local quality gate

GitHub Actions is blocked on this account, so nothing checks a change unless
someone runs the checks themselves. This page covers the three pieces that
make up the gate:

1. `scripts/check.sh`: the one command to run before saying "ready to merge".
2. Hashed lockfiles in `requirements/`, so every install is identical and tamper-evident.
3. Pre-commit hooks that catch the cheap problems (secrets, lint, big files) on commit.

## `scripts/check.sh`

```bash
scripts/check.sh             # standard gate, about 1 minute
scripts/check.sh --quick     # skips soak, audit and SBOM (fast loop while working)
scripts/check.sh --full      # ruff + mypy on the whole repo, 3,000-cycle soak
scripts/check.sh --notify    # also sends an ntfy alert if it fails (nightly use)
scripts/check.sh --no-install  # use the current Python env (PYTHON=/path/to/python)
scripts/check.sh --android   # also the Android unit tests, incl. API contract snapshots
```

By default it builds `.venv` from `requirements/dev.lock` (exact, hash-checked,
via `uv pip sync`), then runs these steps. It exits non-zero if any of them fail:

| Step | What fails it |
|---|---|
| Secrets (gitleaks) | a token, key or password anywhere in git history, staged or unstaged changes, or new untracked files |
| Lockfiles current | `pyproject.toml` dependencies changed without running `requirements/update.sh` |
| Ruff + mypy | problems in Python files changed versus `origin/main` (whole repo with `--full`; there, old mypy errors in `src/` show as WARN until they're cleared, and `CHECK_MYPY_STRICT=1` makes them fail) |
| Tests | any failure in `tests/unit`, `tests/e2e` and `tests/contract` |
| OpenAPI snapshots | the API changed but `docs/openapi.json` / the Android contract snapshots weren't regenerated (`scripts/export_openapi.py`) |
| Android (`--android`) | the app's unit tests, including `ContractSnapshotTest`, which decodes every server snapshot with the app's models and fails if the app expects a field the server doesn't send |
| Soak | an invariant broke in a 300-cycle soak run with shorts and restarts (`scripts/soak.py`) |
| pip-audit | a pinned package in any lockfile has a known vulnerability (PyPI advisory database) |
| SBOM | the CycloneDX SBOM of the deploy profile couldn't be written to `build/sbom.json` |
| `.env` check | only if a `.env` exists: `deploy/check_env.py` finds an unsafe or broken setting |

Lint and type checks only cover changed files because older code still has
lint debt. Once that's cleaned up, the default can switch to `--full`.

Tools: [uv](https://docs.astral.sh/uv/) is required. pip-audit and
cyclonedx-py run through `uvx` at pinned versions. gitleaks comes from `PATH`
if it's installed. Otherwise the script builds the pinned version with
`go install`, which is checksum-verified by the Go module proxy, and caches it
in `~/.cache/trading-ai/bin`. Failing that, it uses the
`ghcr.io/gitleaks/gitleaks` image.

### When the secrets step fails

The repository is public. If gitleaks finds a real secret that was pushed,
assume it's already been copied:

1. Rotate it first: `trading-ai rotate-token` for the API tokens, a new key
   pair in the Alpaca dashboard, a new ntfy token, and so on.
2. Then remove it from the code. Rewriting git history doesn't un-leak it.

If gitleaks flags something that isn't a secret, add its fingerprint (printed
in the report) to `.gitleaksignore`, with a comment saying why.

## Lockfiles (`requirements/*.lock`)

Each lockfile is a universal lock (Python 3.11–3.13, all platforms) with a
sha256 hash for every package:

| File | Installs | Used by |
|---|---|---|
| `base.lock` | core dependencies | minimal engine |
| `api.lock` | + FastAPI, uvicorn | engine + phone API |
| `postgres.lock` | + psycopg | Postgres deployments |
| `alpaca.lock` | + alpaca-py | Alpaca broker |
| `deploy.lock` | alpaca + api + postgres | what the Dockerfile installs by default |
| `dev.lock` | + test and lint tools | development and `check.sh` |

Heavy optional extras (torch, rl, sentiment, …) aren't locked, so the locks
stay small.

Install from a lock (hashes are checked; a tampered package fails):

```bash
uv pip sync --require-hashes requirements/deploy.lock && uv pip install --no-deps .
# or with plain pip:
pip install --require-hashes -r requirements/deploy.lock && pip install --no-deps .
```

Change dependencies by editing `pyproject.toml` (the data/AI thread owns it),
then run `requirements/update.sh` and commit the locks. Use
`requirements/update.sh --upgrade` to move every pin to the newest allowed
version, for example to pick up a security fix that pip-audit reported. Two
installs from the same lock give an identical `pip freeze` (checked when the
locks were added).

## Pre-commit hooks

```bash
.venv/bin/pre-commit install     # installs both the pre-commit and pre-push hooks
```

* On commit: large files (over 1 MB, except APKs), merge conflict markers,
  YAML/TOML syntax, private keys, gitleaks, ruff and mypy on the staged
  Python files, and the lockfiles when `pyproject.toml` changes.
* On push: the unit tests (`-x`, stops at the first failure).

Ruff and mypy run from `.venv`, so they're exactly the versions in
`dev.lock`, the same ones `check.sh` uses.

## Nightly gate on the server

The server runs the gate on the latest `main` every night and sends an ntfy
alert to the phone if it fails. The alert uses the same
`TRADING_NOTIFY_NTFY_*` settings as trading alerts. Use a separate checkout so
the running engine's files are never touched:

```bash
sudo -u trading git clone https://github.com/devalfie/trading-ai.git /opt/trading-ai-gate
```

`/etc/systemd/system/trading-ai-gate.service`:

```ini
[Unit]
Description=trading-ai nightly quality gate
After=network-online.target

[Service]
Type=oneshot
User=trading
WorkingDirectory=/opt/trading-ai-gate
EnvironmentFile=/opt/trading-ai/.env
ExecStartPre=/usr/bin/git fetch --quiet origin main
ExecStartPre=/usr/bin/git reset --quiet --hard origin/main
ExecStart=/opt/trading-ai-gate/scripts/check.sh --full --notify
Nice=10
```

`/etc/systemd/system/trading-ai-gate.timer`:

```ini
[Unit]
Description=Run the trading-ai quality gate nightly

[Timer]
OnCalendar=*-*-* 03:40
RandomizedDelaySec=15m
Persistent=true

[Install]
WantedBy=timers.target
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now trading-ai-gate.timer
journalctl -u trading-ai-gate -n 100     # last run's output
```

`EnvironmentFile` is only there for the ntfy settings. The gate never starts
the engine or uses broker keys. `.env` is outside the gate checkout, so the
`.env` step is skipped there.

If Actions stays blocked and you want a web UI for results, a self-hosted
Forgejo with `act_runner` can mirror the repo and run `scripts/check.sh` on
every push. That's optional; the timer above is enough for one person.
