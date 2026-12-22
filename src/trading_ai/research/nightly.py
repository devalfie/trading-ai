"""
Nightly study job (phase 3 Track E item 2).

    python -m trading_ai.research.nightly            # uses TRADING_AI_DATA_PROVIDER
    TRADING_AI_DATA_PROVIDER=alpaca python -m trading_ai.research.nightly --symbols SPY,QQQ,GLD,TLT

Each run:
1. fetches daily bars and stores them as content-hashed snapshots;
2. runs the live-engine tournament (:func:`run_tournament`);
3. writes ``<out>/<date>.json`` (scores, snapshot hashes, git commit, settings) and a
   ``research_runs`` row in the trading database (``TRADING_AI_DATABASE_URL``);
4. sends one line to the phone through ntfy (``TRADING_NOTIFY_NTFY_*``), if set.

It never trades and never changes configuration: promotion stays with the gates.
Results on the synthetic provider are flagged as such and are not evidence.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import click
from loguru import logger

from trading_ai.core.models import TimeFrame
from trading_ai.research.snapshots import BarSnapshotStore
from trading_ai.research.tournament import TournamentResult, run_tournament

DEFAULT_SYMBOLS = "SPY,QQQ,AAPL,MSFT,GLD,TLT"


def _git_commit() -> str | None:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True,
                             text=True, timeout=5, check=False, encoding="utf-8")
        return out.stdout.strip() or None
    except Exception:
        return None


def summary_line(result: TournamentResult, source: str, previous: dict[str, Any] | None) -> str:
    best = result.best()
    if best is None:
        return f"Nightly study ({source}): no scores"
    comp = next((s for s in result.scores if s.name.startswith("composite")), None)
    parts = [f"Nightly study ({source}, {len(result.symbols)} symbols, OOS from {result.split}):",
             f"best {best.name} Sharpe {best.sharpe:.2f} (DSR {best.dsr:.2f}, {best.ret:+.1%})"]
    if comp is not None and comp is not best:
        parts.append(f"composite {comp.sharpe:.2f}")
    parts.append(f"hold {result.buy_hold:+.1%}")
    if previous:
        prev_best = (previous.get("tournament", {}).get("scores") or [{}])[0]
        if prev_best.get("name") and prev_best.get("name") != best.name:
            parts.append(f"leader changed from {prev_best['name']}")
    if best.dsr >= 0.95:
        parts.append("DSR clears 0.95: review for promotion")
    if source == "synthetic":
        parts.append("[synthetic data, not evidence]")
    return " ".join(parts)


def _previous(out_dir: Path, today: str) -> dict[str, Any] | None:
    runs = sorted(p for p in out_dir.glob("*.json") if p.stem < today)
    if not runs:
        return None
    try:
        return json.loads(runs[-1].read_text(encoding="utf-8"))
    except Exception:
        return None


def run_shadow_check(recorder: Any, *, store: Any = None, notifier: Any = None,
                     now: datetime | None = None) -> dict[str, Any] | None:
    """Nightly champion-vs-challenger comparison from the live shadow log (if any)."""
    from trading_ai.mlops.shadow import compare
    from trading_ai.mlops.shadow import summary_line as shadow_line

    now = now or datetime.now(UTC)
    rep = compare(recorder, now=now)
    if not rep.scores:
        return None
    line = shadow_line(rep)
    best = rep.scores[0]
    report = {"date": now.date().isoformat(), "generated_at": now.isoformat(), "source": "live",
              "git_commit": _git_commit(), "summary": line, "shadow": rep.to_dict(),
              # same keys the research_runs row reads for nightly studies
              "tournament": {"symbols": [], "buy_hold": None,
                             "scores": [{"name": best.strategy, "sharpe": best.sharpe,
                                         "dsr": None}]}}
    if store is not None:
        try:
            report["run_id"] = store.record(report, kind="shadow")
        except Exception as exc:
            logger.warning(f"Shadow check not saved to the database: {exc}")
    if notifier is not None:
        from trading_ai.notify.base import Alert
        try:
            notifier.send(Alert(title="Shadow strategy check", message=line,
                                priority="default" if rep.recommendation else "low",
                                tags=("mag",), kind="research"))
        except Exception as exc:
            logger.warning(f"Shadow summary not sent: {exc}")
    return report


def run_nightly(provider: Any, symbols: list[str], *, out_dir: Path, snapshot_root: Path,
                source: str, years: int = 10, notifier: Any = None, store: Any = None,
                now: datetime | None = None, **tournament_kw: Any) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    today = now.date().isoformat()
    end = now.replace(tzinfo=None)
    start = end - timedelta(days=365 * years)
    snapshots = BarSnapshotStore(snapshot_root)
    tape, refs = snapshots.snapshot(provider, symbols, TimeFrame.D1, start, end, source=source)
    tape = {s: df for s, df in tape.items() if len(df) > tournament_kw.get("warmup", 260) + 100}
    if not tape:
        raise RuntimeError("no symbol returned enough daily bars")
    result = run_tournament(tape, progress=logger.info, **tournament_kw)

    out_dir.mkdir(parents=True, exist_ok=True)
    previous = _previous(out_dir, today)
    line = summary_line(result, source, previous)
    report = {
        "date": today,
        "generated_at": now.isoformat(),
        "source": source,
        "git_commit": _git_commit(),
        "snapshots": {s: r.__dict__ for s, r in refs.items() if s in tape},
        "tournament": result.to_dict(),
        "summary": line,
    }
    path = out_dir / f"{today}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    tmp.replace(path)
    logger.info(f"Nightly study written to {path}")
    if store is not None:
        try:
            report["run_id"] = store.record(report)
        except Exception as exc:  # the JSON file is the record of truth
            logger.warning(f"Nightly study not saved to the database: {exc}")

    if notifier is not None:
        from trading_ai.notify.base import Alert
        try:
            notifier.send(Alert(title="Nightly strategy study", message=line, priority="low",
                                tags=("chart_with_upwards_trend",), kind="research"))
        except Exception as exc:  # a failed push must not fail the study
            logger.warning(f"Nightly summary not sent: {exc}")
    return report


@click.command()
@click.option("--symbols", default=DEFAULT_SYMBOLS, show_default=True)
@click.option("--years", default=10, show_default=True)
@click.option("--out", "out_dir", default="data/research/nightly", show_default=True)
@click.option("--snapshots", "snapshot_root", default="data/research/snapshots",
              show_default=True)
@click.option("--no-notify", is_flag=True, help="Don't send the phone summary")
@click.option("--no-db", is_flag=True, help="Don't write the research_runs row")
def main(symbols: str, years: int, out_dir: str, snapshot_root: str, no_notify: bool,
         no_db: bool) -> None:
    from trading_ai.data import default_provider
    from trading_ai.notify import notifier_from_env
    from trading_ai.research.store import ResearchStore

    logger.remove()
    logger.add(sys.stderr, level="INFO", filter=lambda r: r["name"].startswith(
        "trading_ai.research"))
    source = (os.environ.get("TRADING_AI_DATA_PROVIDER") or "yfinance").strip().lower()
    provider = default_provider(cache_ttl_seconds=3600, disk_cache=True)
    notifier = None if no_notify else notifier_from_env()
    store = None if no_db else ResearchStore()
    syms = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    report = run_nightly(provider, syms, out_dir=Path(out_dir), snapshot_root=Path(snapshot_root),
                         source=source, years=years, notifier=notifier, store=store)
    click.echo(report["summary"])
    if store is not None:   # the shadow log lives in the same trading database
        from trading_ai.mlops.shadow import ShadowRecorder
        shadow = run_shadow_check(ShadowRecorder({}, engine=store.engine), store=store,
                                  notifier=notifier)
        if shadow is not None:
            click.echo(shadow["summary"])
    close = getattr(notifier, "close", None)
    if callable(close):   # background notifier: deliver before the process exits
        close()


if __name__ == "__main__":
    main()
