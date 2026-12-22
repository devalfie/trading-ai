#!/usr/bin/env python
"""
The backtest arena: score any engine candidate the same way and count every try.

    python scripts/arena.py suites
    python scripts/arena.py run -c champion -c tsmom_12_1 -c my_idea.yaml -s tech4
    python scripts/arena.py leaderboard

A candidate is a built-in (``champion`` = config/strategies.yaml at this commit,
``tsmom_12_1``) or a YAML file (see trading_ai.research.arena.candidates). Each
(candidate, window) replays through the live engine in its own process. Every
run is appended to the shared trial ledger, whose size charges the deflated
Sharpe, and the leaderboard is regenerated.

Suites: ``tech4`` (suite 1), ``etf`` (suite 2), ``crisis`` (suite 3) for tuning;
``locked`` (suite 4, 2024-2026) only by the conductor, once per candidate that
passed HOLDOUT, with ``--vault-who`` and ``--vault-change`` (each opening is
written to the holdout log before any price is read). The merge scoreboard's
holdouts are scored only by ``scripts/benchmark.py``. Suites 2-4 need the price
corpus (``trading_ai.research.data``, files in /mnt/project-files/research/data).
"""

from __future__ import annotations

import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import click
from loguru import logger

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from trading_ai.research.arena.candidates import Candidate, load_candidate  # noqa: E402
from trading_ai.research.arena.data import load_prices  # noqa: E402
from trading_ai.research.arena.engine import run_window  # noqa: E402
from trading_ai.research.arena.leaderboard import render  # noqa: E402
from trading_ai.research.arena.ledger import Ledger, arena_dir  # noqa: E402
from trading_ai.research.arena.scoring import score  # noqa: E402
from trading_ai.research.arena.suites import SUITES, Window  # noqa: E402

RESTRICTED = {"bench": "use scripts/benchmark.py",
              "locked": "conductor only, once per candidate: pass --vault-who and --vault-change"}


def git(*args: str) -> str:
    try:
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True,
                              check=True, encoding="utf-8").stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def _job(args: tuple[Candidate, str, Window, int, float | None, dict[str, str]]
         ) -> dict[str, Any]:
    cand, suite, w, n_trials, sd, vault = args
    logger.remove()
    logger.add(sys.stderr, level="ERROR")
    run = run_window(w, cand, **vault)
    return {"candidate": cand.name, "suite": suite, "window": w.name,
            "config_hash": cand.config_hash(), "env": cand.env,
            "score": score(run, n_trials=n_trials, trial_sharpe_std=sd)}


def write_leaderboard(ledger: Ledger) -> Path:
    path = arena_dir() / "leaderboard.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(ledger.records()), encoding="utf-8")
    return path


@click.group()
def cli() -> None:
    """Backtest arena."""


@cli.command()
def suites() -> None:
    """List the suites."""
    for s in SUITES.values():
        state = "ready" if s.ready else "waiting for data"
        note = f" ({RESTRICTED[s.name]})" if s.name in RESTRICTED else ""
        click.echo(f"{s.name:8s} {state:17s} {s.description}{note}")


@cli.command()
@click.option("-c", "--candidate", "cands", multiple=True, required=True,
              help="Built-in name or candidate YAML (repeatable)")
@click.option("-s", "--suite", "suite_names", multiple=True, default=("tech4",),
              show_default=True)
@click.option("--jobs", default=3, show_default=True)
@click.option("--ledger/--no-ledger", "use_ledger", default=True, show_default=True,
              help="--no-ledger: a dry run that is not counted (don't quote its numbers)")
@click.option("--vault-who", default="", help="Locked suite only: who is opening it")
@click.option("--vault-change", default="", help="Locked suite only: the candidate change")
def run(cands: tuple[str, ...], suite_names: tuple[str, ...], jobs: int,
        use_ledger: bool, vault_who: str, vault_change: str) -> None:
    """Score candidates on suites."""
    candidates = [load_candidate(c) for c in cands]
    ledger = Ledger()
    work = []
    for name in suite_names:
        vault: dict[str, str] = {}
        if name == "locked" and vault_who.strip() and vault_change.strip():
            if not use_ledger:
                raise click.ClickException("the locked suite is always counted")
            vault = {"vault_who": vault_who, "vault_change": vault_change}
        elif name in RESTRICTED:
            raise click.ClickException(f"suite {name}: {RESTRICTED[name]}")
        suite = SUITES.get(name)
        if suite is None or not suite.ready:
            raise click.ClickException(f"suite {name} is not available")
        n = ledger.trial_count(name) + len(candidates) * len(suite.windows)
        sd = ledger.sharpe_std(name)
        work += [(c, name, w, n, sd, vault) for c in candidates for w in suite.windows]
    load_prices()   # download + verify once before forking
    t0 = datetime.now(UTC)
    with ProcessPoolExecutor(max_workers=max(1, min(jobs, len(work)))) as pool:
        results = list(pool.map(_job, work))
    meta = {"git_sha": git("rev-parse", "HEAD"), "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
            "dirty": bool(git("status", "--porcelain", "--untracked-files=no")),
            "time": t0.isoformat(timespec="seconds")}
    click.echo(f"{'candidate':24s} {'suite':8s} {'Sharpe':>7s} {'DSR':>5s} {'CAGR':>7s} "
               f"{'max DD':>7s} {'expo':>6s} {'trades':>6s}")
    for r in results:
        r.update(meta)
        s = r["score"]
        click.echo(f"{r['candidate']:24s} {r['suite']:8s} {s['sharpe']:7.2f} {s['dsr']:5.2f} "
                   f"{s['cagr']:+7.2%} {s['max_drawdown']:7.1%} {s['exposure']:6.1%} "
                   f"{s['trades']:6d}")
        if use_ledger:
            ledger.append(r)
    if use_ledger:
        click.echo(f"\nledger: {ledger.path} ({len(ledger.records())} trials)")
        click.echo(f"leaderboard: {write_leaderboard(ledger)}")
    else:
        click.echo("\n(dry run: not counted in the ledger)")


@cli.command()
def leaderboard() -> None:
    """Regenerate and print the leaderboard."""
    ledger = Ledger()
    path = write_leaderboard(ledger)
    click.echo(path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    cli()
