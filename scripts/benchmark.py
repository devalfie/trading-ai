#!/usr/bin/env python
"""
The engine scoreboard: one fixed, repeatable backtest on real prices.

    python scripts/benchmark.py                          # run, save <git-sha>.json
    python scripts/benchmark.py --compare main.json      # + markdown table vs a baseline

The engine is built the way ``trading-ai run`` builds it (config/strategies.yaml
through ``build_routers``, default ``RiskParameters``, ``TradingLimits.from_env``,
``ExitConfig.from_env``, the portfolio overlay from env) and replayed bar by
bar through ``SimRunner`` with next-open fills and 5 + 2 bps costs. Each window
starts a fresh $100,000 account.

Windows (fixed; change them only with the conductor):

* ``TUNE``     2001-03-13 .. 2008-12-31  AAPL MSFT IBM GOOG  — tune on this only
* ``HOLDOUT``  2009-01-01 .. 2013-02-28  AAPL MSFT IBM GOOG  — never tune on it
* ``HOLDOUT2`` 2013-03-01 .. 2017-11-10  S&P 500 index, Nasdaq Composite, MSFT —
  other instruments and later years, so wins on four tech names must generalise

Prices are real daily bars (split/dividend adjusted where the source has
``Adj Close``) shipped inside pinned PyPI wheels, downloaded once by URL and
SHA-256 into ``~/.cache/trading-ai/bench`` (no API keys needed):
bokeh_sampledata (the four stocks to 2013), arch (indices 1999-2018) and
pmdarima (MSFT to 2017). The indices are price indices (no dividends) traded
as if they were ETFs.

Any ``TRADING_*`` variables set when it runs are recorded in the JSON, so a
branch can show an option's effect (e.g. an exit or sizing setting) without
changing defaults.
"""

from __future__ import annotations

import importlib.util
import json
import os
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

from trading_ai.research.arena.candidates import BUILTINS  # noqa: E402
from trading_ai.research.arena.data import WHEELS, load_prices  # noqa: E402
from trading_ai.research.arena.engine import (  # noqa: E402
    CAPITAL,
    COMMISSION_BPS,
    MAX_HISTORY,
    SLIPPAGE_BPS,
    WARMUP,
)
from trading_ai.research.arena.engine import run_window as _replay  # noqa: E402
from trading_ai.research.arena.leaderboard import render  # noqa: E402
from trading_ai.research.arena.ledger import Ledger  # noqa: E402
from trading_ai.research.arena.scoring import score  # noqa: E402
from trading_ai.research.arena.suites import BENCH, Window  # noqa: E402
from trading_ai.sim.backtest import round_trips  # noqa: E402

_spec = importlib.util.spec_from_file_location("trading_backtest_report",
                                               ROOT / "scripts" / "backtest_report.py")
assert _spec and _spec.loader
_report = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("trading_backtest_report", _report)
_spec.loader.exec_module(_report)
stats = _report.stats

WINDOWS = BENCH.windows
__all__ = ["WHEELS", "WINDOWS", "load_prices", "run_window", "table", "verdict"]
KEYS = ("total_return", "cagr", "sharpe", "max_drawdown", "closed_trades", "win_rate",
        "profit_factor", "profit", "biggest_win", "biggest_loss")


def run_window(w: Window) -> dict[str, Any]:
    logger.remove()
    logger.add(sys.stderr, level="ERROR")
    run = _replay(w, BUILTINS["champion"])
    s = stats(run.equity, round_trips(run.orders), len(run.orders), CAPITAL)
    arena = score(run)
    return {"window": w.name, "start": s["start"], "end": s["end"], "symbols": list(w.symbols),
            "orders": s["orders"], "errors": len(run.errors),
            "buy_hold_equal_weight": _report_bh(run),
            "exposure": arena["exposure"], "turnover": arena["turnover"],
            "sharpe_ci": arena["sharpe_ci"], "vs_buy_hold_cagr": arena["vs_buy_hold_cagr"],
            **{k: s.get(k) for k in KEYS}}


def _report_bh(run: Any) -> float:
    eq = run.equity
    closes = [df.loc[eq.index[0]:eq.index[-1], "close"] for df in run.tape.values()]
    hold = [float(c.iloc[-1] / c.iloc[0] - 1) for c in closes if len(c) > 1]
    return sum(hold) / len(hold) if hold else 0.0


# ── output ───────────────────────────────────────────────────

def _git(*args: str) -> str:
    try:
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True,
                              check=True, encoding="utf-8").stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def table(cur: dict[str, Any], base: dict[str, Any] | None) -> str:
    """Markdown table for a PR body: baseline vs this run, per window."""
    rows = ["| window | run | Sharpe | CAGR | max DD | trades | profit factor |",
            "|---|---|---:|---:|---:|---:|---:|"]
    for name in (w.name for w in WINDOWS):
        for label, res in (("main", base), ("this", cur)):
            r = (res or {}).get("windows", {}).get(name)
            if not r or res is None:
                continue
            pf = r.get("profit_factor")
            rows.append(f"| {name} | {label} {res.get('git_sha', '')[:7]} | {r['sharpe']:.2f} | "
                        f"{r['cagr']:+.2%} | {r['max_drawdown']:.1%} | {r['closed_trades']} | "
                        f"{'n/a' if pf is None else f'{pf:.2f}'} |")
    return "\n".join(rows)


def verdict(cur: dict[str, Any], base: dict[str, Any]) -> str:
    """The swarm merge rule on HOLDOUT (plus HOLDOUT2 as a second opinion)."""
    out = []
    for name in ("HOLDOUT", "HOLDOUT2"):
        c, b = cur["windows"].get(name), base["windows"].get(name)
        if not c or not b:
            continue
        ok = c["sharpe"] >= b["sharpe"] and c["max_drawdown"] >= b["max_drawdown"]
        out.append(f"{name}: {'PASS' if ok else 'FAIL'} (Sharpe {b['sharpe']:.2f} → "
                   f"{c['sharpe']:.2f}, max DD {b['max_drawdown']:.1%} → {c['max_drawdown']:.1%})")
    return "\n".join(out)


def ledger_label(doc: dict[str, Any], main_sha: str | None = None) -> str:
    """'main' for a clean run of origin/main's commit, else the branch (and env, if any),
    so branch runs never pose as the champion on the leaderboard."""
    main_sha = _git("rev-parse", "origin/main") if main_sha is None else main_sha
    if doc["git_sha"] == main_sha and not doc["dirty"] and not doc["env"]:
        return "main"
    label = f"{doc['branch'] or 'detached'}@{doc['git_sha'][:7]}"
    if doc["dirty"]:
        label += "*"
    if doc["env"]:
        label += " " + " ".join(f"{k}={v}" for k, v in doc["env"].items())
    return label


def _to_ledger(doc: dict[str, Any]) -> None:
    led = Ledger()
    cand = BUILTINS["champion"]
    label = ledger_label(doc)
    for name, r in doc["windows"].items():
        led.append({"candidate": label, "suite": "bench", "window": name,
                    "config_hash": cand.config_hash(), "env": doc["env"],
                    "git_sha": doc["git_sha"], "branch": doc["branch"], "dirty": doc["dirty"],
                    "time": doc["created"],
                    "score": {"sharpe": r["sharpe"], "sharpe_ci": r.get("sharpe_ci"),
                              "dsr": None, "n_trials": None, "cagr": r["cagr"],
                              "total_return": r["total_return"],
                              "max_drawdown": r["max_drawdown"],
                              "exposure": r.get("exposure", 0.0),
                              "turnover": r.get("turnover", 0.0), "trades": r["closed_trades"],
                              "win_rate": r.get("win_rate"),
                              "profit_factor": r.get("profit_factor"),
                              "vs_buy_hold_cagr": r.get("vs_buy_hold_cagr", 0.0)}})


@click.command()
@click.option("--out", "out_dir", type=click.Path(path_type=Path), default=None,
              help="Directory for <git-sha>.json (default /mnt/project-files/bench if it "
                   "exists, else ./bench-results)")
@click.option("--compare", "compare", type=click.Path(exists=True, path_type=Path),
              default=None, help="Baseline JSON to compare against (e.g. main's)")
@click.option("--windows", default=",".join(w.name for w in WINDOWS), show_default=True)
@click.option("--jobs", default=3, show_default=True, help="Windows run in parallel")
@click.option("--ledger/--no-ledger", default=True, show_default=True,
              help="Also count the run in the arena's trial ledger")
def main(out_dir: Path | None, compare: Path | None, windows: str, jobs: int,
         ledger: bool) -> None:
    wanted = {x.strip().upper() for x in windows.split(",") if x.strip()}
    todo = [w for w in WINDOWS if w.name in wanted]
    if not todo:
        raise click.ClickException(f"no such window; pick from {[w.name for w in WINDOWS]}")
    load_prices()   # download + verify once before forking
    t0 = datetime.now(UTC)
    with ProcessPoolExecutor(max_workers=max(1, min(jobs, len(todo)))) as pool:
        results = list(pool.map(run_window, todo))

    sha = _git("rev-parse", "HEAD") or "unknown"
    dirty = bool(_git("status", "--porcelain", "--untracked-files=no"))
    doc = {
        "git_sha": sha, "dirty": dirty, "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
        "created": t0.isoformat(timespec="seconds"),
        "seconds": round((datetime.now(UTC) - t0).total_seconds()),
        "settings": {"capital": CAPITAL, "commission_bps": COMMISSION_BPS,
                     "slippage_bps": SLIPPAGE_BPS, "fills": "next_open", "warmup": WARMUP,
                     "max_history": MAX_HISTORY},
        "env": {k: v for k, v in sorted(os.environ.items())
                if k.startswith("TRADING_") and "KEY" not in k and "SECRET" not in k
                and "TOKEN" not in k and "PASSWORD" not in k},
        "windows": {r["window"]: r for r in results},
    }
    if out_dir is None:
        shared = Path("/mnt/project-files/bench")
        out_dir = shared if shared.parent.is_dir() else ROOT / "bench-results"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{sha}{'-dirty' if dirty else ''}.json"
    path.write_text(json.dumps(doc, indent=2, default=str), encoding="utf-8")
    if ledger:
        _to_ledger(doc)
        lb = Ledger().path.parent / "leaderboard.md"
        lb.write_text(render(Ledger().records()), encoding="utf-8")

    base = json.loads(compare.read_text(encoding="utf-8")) if compare else None
    click.echo(table(doc, base))
    if base:
        click.echo("\n" + verdict(doc, base))
    if dirty:
        click.echo("\nnote: uncommitted changes; commit before quoting this run in a PR")
    click.echo(f"\nwrote {path}")


if __name__ == "__main__":
    main()
