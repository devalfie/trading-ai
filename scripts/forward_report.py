#!/usr/bin/env python
"""
The forward paper record (spec 4.4). Needs no API keys.

    python scripts/forward_report.py record     # once after each US close
    python scripts/forward_report.py report     # any time, offline
    python scripts/forward_report.py adopt      # once, before a laptop's first start

``record`` writes the day's intended orders for the champion, challengers,
T-bills, SPY, 60/40, a 200-day trend rule and the market-scan shortlist to the
audit log (plus a trial fund list, kept apart from them) in the trading database
(``TRADING_AI_DATABASE_URL``). Exit 0 = written or already there, 1 = not
written (try again before the next open). ``report`` exits 2 if the audit
chain is broken.
"""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import click
from loguru import logger
from sqlalchemy import create_engine

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from trading_ai.governance import drift  # noqa: E402
from trading_ai.research.forward import adopt, arms, recorder  # noqa: E402
from trading_ai.research.forward import report as reporting  # noqa: E402
from trading_ai.runtime.calendar import MarketCalendar  # noqa: E402
from trading_ai.settings import bootstrap  # noqa: E402
from trading_ai.storage.integrity import DatabaseDamagedError  # noqa: E402
from trading_ai.storage.store import refuse_unusable, resolve_database_url  # noqa: E402


@click.group()
@click.option("--db", default=None, help="Database URL [default: the trading database]")
@click.pass_context
def cli(ctx: click.Context, db: str | None) -> None:
    bootstrap()      # .env and *_FILE secrets, as `trading-ai run` reads them
    logger.remove()
    logger.add(sys.stderr, level="ERROR")    # the replayed engine is chatty
    url = resolve_database_url(db)
    try:
        refuse_unusable(url)     # the engine must find a lost database still lost
    except DatabaseDamagedError as exc:
        raise click.ClickException(str(exc)) from exc
    if url.startswith("sqlite:///"):
        Path(url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
    ctx.obj = create_engine(url)


@cli.command()
@click.option("--symbols", default="AAPL,MSFT", show_default=True,
              help="What the engine arms trade; match `trading-ai run`")
@click.option("--scan-dir", type=click.Path(path_type=Path), default=ROOT / "data" / "universe",
              help="Where the market scan keeps its shortlist")
@click.option("--trials/--no-trials", default=True,
              help="Also follow the trial lists (they are saved after the day itself)")
@click.pass_obj
def record(db_engine: object, symbols: str, scan_dir: Path, trials: bool) -> None:
    from trading_ai.data import default_provider

    # Invented prices would poison a record that is only worth having if real.
    if os.environ.get("TRADING_AI_DATA_PROVIDER", "").lower() == "synthetic":
        click.echo("Not recorded: TRADING_AI_DATA_PROVIDER=synthetic gives invented prices")
        sys.exit(1)
    names = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    calendar, now = MarketCalendar(), datetime.now(UTC)
    try:
        shortlist = recorder.read_shortlist(scan_dir, calendar, now)
        result = recorder.record_day(
            db_engine, default_provider(cache_ttl_seconds=0, disk_cache=False),  # type: ignore[arg-type]
            names, arms.engine_candidates(), arms.benchmarks(), trend=arms.TrendRule(),
            shortlist=shortlist, pool=arms.POOL, spread=arms.SPREAD_FUNDS if trials else (),
            wide=arms.WIDE_STOCKS if trials else (),
            calendar=calendar, now=now)
    except recorder.NotRecordedError as exc:
        click.echo(f"Not recorded: {exc}")
        sys.exit(0 if "already recorded" in str(exc) else 1)
    click.echo(f"Recorded {result.asof}. Audit head {result.head}")
    if result.lost:       # record.sh fails the job on this line, after saving
        click.echo("::error::DAY LOST: no record for "
                   + ", ".join(d.isoformat() for d in result.lost))
    for name, orders in result.orders.items():
        text = ", ".join(f"{o['symbol']} to {o['weight']:.1%}" for o in orders) or "no orders"
        click.echo(f"  {name}: {text}")
    for name, entry in result.trials.items():
        held = ", ".join(f"{s} {w:.1%}" for s, w in entry["weights"].items()) or "nothing"
        click.echo(f"  {name} (trial only): holds {held}; {entry['total']:+.2%} "
                   f"since {entry['since']}")
    try:            # the record is written; a failed comparison must not undo that
        drifted = drift.check_and_alert(db_engine, _alert)  # type: ignore[arg-type]
    except Exception as exc:  # noqa: BLE001
        click.echo(f"Paper account not compared with the test: {exc}")
    else:
        if drifted:
            click.echo(drifted)


@cli.command("adopt")
def adopt_record() -> None:
    """Start this laptop from the record kept on GitHub. Run before the engine's first start."""
    if os.environ.get("TRADING_AI_DATABASE_URL"):
        click.echo("TRADING_AI_DATABASE_URL is set, so nothing was brought over.")
        return
    try:
        click.echo(adopt.adopt(ROOT / "data" / "trading.db"))
    except (adopt.NotAdoptedError, OSError) as exc:
        click.echo(f"The record on GitHub was not brought over: {exc}")
        sys.exit(1)


def _alert(title: str, message: str) -> bool:
    from trading_ai.notify.base import Alert
    from trading_ai.notify.ntfy import NtfyNotifier

    ntfy = NtfyNotifier.from_env()
    return ntfy is not None and ntfy.send(Alert(title=title, message=message, priority="high",
                                                tags=("warning",), kind="governance"))


@cli.command()
@click.option("--out", type=click.Path(path_type=Path), help="Also write the Markdown here")
@click.pass_obj
def report(db_engine: object, out: Path | None) -> None:
    rep = reporting.build(db_engine)  # type: ignore[arg-type]
    text = reporting.markdown(rep)
    click.echo(text)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n", encoding="utf-8")
    if not rep.chain.ok:
        sys.exit(2)


if __name__ == "__main__":
    cli()
