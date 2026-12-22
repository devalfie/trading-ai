#!/usr/bin/env python
"""
The forward paper record (spec 4.4). Needs no API keys.

    python scripts/forward_report.py record     # once after each US close
    python scripts/forward_report.py report     # any time, offline

``record`` writes the day's intended orders for the champion, challengers,
T-bills, SPY and 60/40 to the audit log in the trading database
(``TRADING_AI_DATABASE_URL``). Exit 0 = written or already there, 1 = not
written (try again before the next open). ``report`` exits 2 if the audit
chain is broken.
"""

from __future__ import annotations

import sys
from pathlib import Path

import click
from loguru import logger
from sqlalchemy import create_engine

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from trading_ai.research.forward import arms, recorder  # noqa: E402
from trading_ai.research.forward import report as reporting  # noqa: E402
from trading_ai.storage.store import resolve_database_url  # noqa: E402


@click.group()
@click.option("--db", default=None, help="Database URL [default: the trading database]")
@click.pass_context
def cli(ctx: click.Context, db: str | None) -> None:
    logger.remove()
    logger.add(sys.stderr, level="ERROR")    # the replayed engine is chatty
    url = resolve_database_url(db)
    if url.startswith("sqlite:///"):
        Path(url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
    ctx.obj = create_engine(url)


@cli.command()
@click.option("--symbols", default="AAPL,MSFT", show_default=True,
              help="What the engine arms trade; match `trading-ai run`")
@click.pass_obj
def record(db_engine: object, symbols: str) -> None:
    from trading_ai.data import YFinanceProvider

    names = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    try:
        result = recorder.record_day(
            db_engine, YFinanceProvider(cache_ttl_seconds=0, disk_cache=False),  # type: ignore[arg-type]
            names, arms.engine_candidates(), arms.benchmarks())
    except recorder.NotRecordedError as exc:
        click.echo(f"Not recorded: {exc}")
        sys.exit(0 if "already recorded" in str(exc) else 1)
    click.echo(f"Recorded {result.asof}. Audit head {result.head}")
    for name, orders in result.orders.items():
        text = ", ".join(f"{o['symbol']} to {o['weight']:.1%}" for o in orders) or "no orders"
        click.echo(f"  {name}: {text}")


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
