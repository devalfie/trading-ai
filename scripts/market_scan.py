#!/usr/bin/env python
"""
Scan every US-listed stock and ETF after the close (spec 4.2). No API keys needed.

    python scripts/market_scan.py run      # list, fetch bars, write the shortlist
    python scripts/market_scan.py show     # the latest shortlist, offline

With no keys, prices come from Yahoo: the first ``run`` downloads about two
years per symbol and takes hours; later runs fetch a few days each. With Alpaca
paper keys set (ALPACA_API_KEY, ALPACA_SECRET_KEY) they come from Alpaca in a
few minutes (``--source`` overrides). Either way only data is read, no orders.
A run can be stopped and started again at any time.
Exit 0 = shortlist written, 1 = not finished or data too thin (run again).
"""

from __future__ import annotations

import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import click
from loguru import logger

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from trading_ai.settings import apply_file_secrets, load_env_file  # noqa: E402
from trading_ai.universe import alpaca, listing, scan  # noqa: E402
from trading_ai.universe.bars import Updater  # noqa: E402
from trading_ai.universe.files import read_json  # noqa: E402

DEFAULT_ROOT = ROOT / "data" / "universe"


@click.group()
@click.option("--dir", "root", type=click.Path(path_type=Path), default=DEFAULT_ROOT,
              show_default=True, help="Where listings, bars and shortlists are kept")
@click.pass_context
def cli(ctx: click.Context, root: Path) -> None:
    ctx.obj = root


@cli.command()
@click.option("--max-minutes", type=float, help="Stop after this long; the next run continues")
@click.option("--top", type=click.IntRange(1, 500), default=50, show_default=True)
@click.option("--source", type=click.Choice(["auto", "yahoo", "alpaca"]), default="auto",
              show_default=True, help="auto: Alpaca if its keys are set, else Yahoo")
@click.pass_obj
def run(root: Path, max_minutes: float | None, top: int, source: str) -> None:
    logger.remove()
    logger.add(sys.stderr, level="INFO")
    load_env_file(str(ROOT / ".env"))
    apply_file_secrets()
    keys = alpaca.credentials()
    if source == "alpaca" and keys is None:
        raise click.ClickException("set ALPACA_API_KEY and ALPACA_SECRET_KEY")
    client = alpaca.Client(*keys) if keys and source != "yahoo" else None
    now = datetime.now(UTC)
    session = scan.last_completed_session(now)
    try:
        table, listed_on = listing.todays_listing(
            root, now.date(), fallback=client.listing if client else None)
    except listing.ListingError as exc:
        click.echo(f"Not scanned: {exc}")
        sys.exit(1)
    symbols = [listing.yahoo_symbol(s) for s in table.loc[table["excluded"] == "", "symbol"]]
    click.echo(f"{len(table)} securities listed on {listed_on}, {len(symbols)} to scan "
               f"for {session}")
    deadline = now + timedelta(minutes=max_minutes) if max_minutes else None
    updater = alpaca.AlpacaUpdater(root, client) if client else Updater(root)
    click.echo(f"Prices from {'Alpaca' if client else 'Yahoo'}")
    update = updater.run(symbols, date.fromisoformat(session), deadline)
    click.echo(f"Bars: {update.fetched} fetched, {update.skipped} already done, "
               f"{update.missing} without data, {update.failed} failed")
    for line in update.errors:
        click.echo(f"  {line}")
    doc = scan.evaluate(table, root, session, update, scan.Filters(size=top))
    path = scan.save(doc, root)
    _print(doc)
    click.echo(f"Written to {path}")
    sys.exit(0 if doc["status"] == "ok" else 1)


@cli.command()
@click.pass_obj
def show(root: Path) -> None:
    doc = read_json(root / "shortlist" / "latest.json")
    if not doc:
        click.echo("No scan yet")
        sys.exit(1)
    _print(doc)
    if not scan.load_shortlist(root):
        click.echo("Not usable for new positions now.")


def _print(doc: dict) -> None:
    click.echo(f"Session {doc['session']}: {doc['status']} {doc['reason']}".rstrip())
    click.echo(f"  {doc['scanned']} scanned, {doc['coverage']:.0%} up to date, "
               f"{doc['passed']} passed the filters, {len(doc['shortlist'])} shortlisted")
    for row in doc["shortlist"][:10]:
        click.echo(f"  {row['symbol']:<7} {row['price']:>10.2f}  "
                   f"${row['dollar_volume'] / 1e6:>10,.0f}M a day")


if __name__ == "__main__":
    cli()
