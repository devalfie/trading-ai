"""
`trading-ai statement`, `trading-ai gains`, `trading-ai export` and
`trading-ai retention` — statements, tax reports, raw exports and pruning.
"""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime, time
from decimal import Decimal
from pathlib import Path

import click

from trading_ai.cli.ui import console, error, info, print_banner, success, tip, warn

FX_FILE_ENV = "TRADING_REPORTING_FX_FILE"
TZ_ENV = "TRADING_REPORTING_TZ"

_db_option = click.option("--db", "db_url", default=None, envvar="TRADING_AI_DATABASE_URL",
                          help="Database URL [default: sqlite:///data/trading.db]")
_out_option = click.option("--out", "out", type=click.Path(dir_okay=False, path_type=Path),
                           default=None, help="Write to this file instead of the terminal")


def _engine(db_url: str | None):  # type: ignore[no-untyped-def]
    from trading_ai.storage import TradingStore
    return TradingStore(db_url)


def _emit(text: str, out: Path | None) -> None:
    if out is None:
        sys.stdout.write(text)
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    success(f"Wrote {out}")


def _pick_book(engine, book: str | None) -> str:  # type: ignore[no-untyped-def]
    from trading_ai.reporting.sources import books
    if book:
        return book
    found = books(engine)
    if not found:
        error("No trading history in this database yet.")
        raise SystemExit(1)
    if len(found) > 1:
        info(f"Using the most recently active book {found[0]!r} "
             f"(others: {', '.join(found[1:4])}{'…' if len(found) > 4 else ''}). Pick one with --book.")
    return found[0]


def _period(month_: str | None, tax_year: str | None, year: int | None,
            start: datetime | None, end: datetime | None, tz: str):  # type: ignore[no-untyped-def]
    from trading_ai.reporting import periods
    chosen = sum(x is not None for x in (month_, tax_year, year)) + (start is not None)
    if chosen != 1:
        raise click.UsageError("Pick exactly one of --month, --tax-year, --year or --from/--to.")
    try:
        if month_:
            return periods.month(month_, tz)
        if tax_year:
            return periods.uk_tax_year(tax_year)
        if year:
            return periods.calendar_year(year, tz)
        if end is None:
            raise click.UsageError("--from needs --to.")
        assert start is not None
        return periods.date_range(start.date(), end.date(), tz)
    except ValueError as exc:
        raise click.UsageError(str(exc)) from None


_period_options = [
    click.option("--month", "month_", default=None, help="Calendar month, e.g. 2026-11"),
    click.option("--tax-year", default=None, help="UK tax year, e.g. 2026-27 (6 Apr 2026 - 5 Apr 2027)"),
    click.option("--year", type=int, default=None, help="Calendar year, e.g. 2026"),
    click.option("--from", "start", type=click.DateTime(["%Y-%m-%d"]), default=None,
                 help="First day (inclusive)"),
    click.option("--to", "end", type=click.DateTime(["%Y-%m-%d"]), default=None,
                 help="Last day (inclusive)"),
]


def _with_period(fn):  # type: ignore[no-untyped-def]
    for opt in reversed(_period_options):
        fn = opt(fn)
    return fn


@click.command("statement")
@_with_period
@click.option("--book", default=None, help="Book to report on [default: most recently active]")
@click.option("--tz", default=lambda: os.environ.get(TZ_ENV, "UTC"), show_default="UTC or $"
              + TZ_ENV, help="Time zone for month and day boundaries")
@click.option("--format", "fmt", type=click.Choice(["text", "csv", "html"]), default="text",
              show_default=True)
@click.option("--no-funding", is_flag=True, help="Leave deposits and withdrawals out")
@_out_option
@_db_option
def statement(month_: str | None, tax_year: str | None, year: int | None, start: datetime | None,
              end: datetime | None, book: str | None, tz: str, fmt: str, no_funding: bool,
              out: Path | None, db_url: str | None) -> None:
    """🧾 Account statement: opening/closing equity, deposits, P&L, fees, trades.

    \b
      trading-ai statement --month 2026-11
      trading-ai statement --tax-year 2026-27 --format html --out reports/2026-27.html
    """
    from trading_ai.reporting import render
    from trading_ai.reporting.statements import build_statement

    period = _period(month_, tax_year, year, start, end, tz)
    store = _engine(db_url)
    try:
        st = build_statement(store.engine, _pick_book(store.engine, book), period,
                             include_funding=not no_funding)
    finally:
        store.dispose()
    if fmt == "csv":
        _emit(render.statement_csv(st), out)
        return
    if fmt == "html":
        _emit(render.statement_html(st), out)
        return
    print_banner(f"Statement {period.label}")
    from rich.table import Table
    table = Table(show_header=False, box=None)
    for k, v in render.statement_summary(st):
        table.add_row(k, render.cell(v))
    console.print(table)
    for w in st.warnings:
        warn(w)
    tip("Use --format csv or --format html with --out to save it.")


def _fx(fx_file: Path | None, fx_rate: str | None):  # type: ignore[no-untyped-def]
    from trading_ai.reporting.fx import ConstantRate, FxError, IdentityRates, TableRates
    try:
        if fx_file is not None:
            return TableRates.from_csv(fx_file)
        if fx_rate is not None:
            return ConstantRate(Decimal(fx_rate))
    except (FxError, ArithmeticError, OSError) as exc:
        raise click.UsageError(f"exchange rates: {exc}") from None
    return IdentityRates()


@click.command("gains")
@_with_period
@click.option("--rules", type=click.Choice(["uk", "fifo"]), default="uk", show_default=True,
              help="uk = HMRC same-day / 30-day / Section 104 matching in GBP; fifo = generic FIFO")
@click.option("--fx-file", type=click.Path(exists=True, dir_okay=False, path_type=Path),
              default=lambda: os.environ.get(FX_FILE_ENV) or None,
              help=f"CSV of date,USD-per-GBP rates [default: ${FX_FILE_ENV}]")
@click.option("--fx-rate", default=None, help="One USD-per-GBP rate for every date (estimate only)")
@click.option("--book", default=None, help="Only this book [default: every live book]")
@click.option("--include-paper", is_flag=True, help="Count paper-trading fills too (for testing)")
@click.option("--format", "fmt", type=click.Choice(["text", "csv", "html"]), default="text",
              show_default=True)
@_out_option
@_db_option
def gains(month_: str | None, tax_year: str | None, year: int | None, start: datetime | None,
          end: datetime | None, rules: str, fx_file: Path | None, fx_rate: str | None,
          book: str | None, include_paper: bool, fmt: str, out: Path | None,
          db_url: str | None) -> None:
    """🏛  Realised capital gains for a tax year (UK rules by default).

    \b
      trading-ai gains --tax-year 2026-27 --fx-file rates.csv --format csv --out cgt.csv
      trading-ai gains --year 2026 --rules fifo --format csv
    """
    from trading_ai.reporting import render
    from trading_ai.reporting.fx import FxError
    from trading_ai.reporting.lots import US_TZ, fifo_gains, uk_gains
    from trading_ai.reporting.sources import tax_fills

    period = _period(month_, tax_year, year, start, end, "Europe/London" if rules == "uk" else US_TZ)
    store = _engine(db_url)
    try:
        fills = tax_fills(store.engine, book=book, live_only=not include_paper)
    finally:
        store.dispose()
    if not fills:
        warn("No live fills found." + ("" if include_paper else " Paper trades don't count; "
                                       "add --include-paper to see them anyway."))
    try:
        if rules == "uk":
            rep = uk_gains(fills, period.first_day, period.last_day, fx=_fx(fx_file, fx_rate))
        else:
            rep = fifo_gains(fills, period.first_day, period.last_day)
    except FxError as exc:
        error(f"Exchange rates: {exc}")
        raise SystemExit(1) from None
    if include_paper:
        rep.warnings.insert(0, "Includes paper-trading fills: not real disposals.")
    if fmt == "csv":
        _emit(render.gains_csv(rep), out)
        return
    if fmt == "html":
        _emit(render.gains_html(rep), out)
        return
    print_banner("Capital gains" if rules == "uk" else "Realised gains")
    from rich.table import Table
    table = Table(show_header=False, box=None)
    for k, v in render.gains_header(rep):
        table.add_row(k, render.cell(v))
    console.print(table)
    for w in rep.warnings:
        warn(w)
    tip("For information only, not tax advice. --format csv --out FILE saves every disposal.")


@click.command("export")
@click.argument("kind", type=click.Choice(["trades", "fills", "orders", "balances", "transfers",
                                           "audit", "events"]))
@click.option("--from", "start", type=click.DateTime(["%Y-%m-%d"]), default=None,
              help="First day, UTC (inclusive)")
@click.option("--to", "end", type=click.DateTime(["%Y-%m-%d"]), default=None,
              help="Last day, UTC (inclusive)")
@click.option("--format", "fmt", type=click.Choice(["csv", "jsonl"]), default="csv", show_default=True)
@click.option("--book", default=None, help="Only this book (where the table has books)")
@_out_option
@_db_option
def export(kind: str, start: datetime | None, end: datetime | None, fmt: str, book: str | None,
           out: Path | None, db_url: str | None) -> None:
    """📤 Export raw history as CSV or JSON Lines.

    \b
      trading-ai export fills --from 2026-04-06 --to 2027-04-05 --out fills.csv
      trading-ai export audit --format jsonl
    """
    from datetime import timedelta

    from trading_ai.reporting.exports import iter_export

    lo = datetime.combine(start.date(), time(), UTC) if start else None
    hi = datetime.combine(end.date() + timedelta(days=1), time(), UTC) if end else None
    store = _engine(db_url)
    try:
        chunks = iter_export(store.engine, kind, lo, hi, fmt, book)
        if out is None:
            for c in chunks:
                sys.stdout.write(c)
        else:
            out.parent.mkdir(parents=True, exist_ok=True)
            with out.open("w", encoding="utf-8", newline="") as fh:
                for c in chunks:
                    fh.write(c)
            success(f"Wrote {out}")
    finally:
        store.dispose()


@click.group("retention")
def retention() -> None:
    """🧹 Keep the database bounded (thin old snapshots, trim old activity)."""


@retention.command("prune")
@click.option("--yes", is_flag=True, help="Actually delete (default is a dry run)")
@_db_option
def prune_cmd(yes: bool, db_url: str | None) -> None:
    """Apply TRADING_RETENTION_* rules. Dry run unless --yes.

    Fills, trades, orders, transfers and the audit log are never pruned.
    """
    from trading_ai.storage.retention import RetentionPolicy, prune

    try:
        policy = RetentionPolicy.from_env()
    except ValueError as exc:
        raise click.UsageError(str(exc)) from None
    store = _engine(db_url)
    try:
        report = prune(store.engine, policy, dry_run=not yes)
    finally:
        store.dispose()
    print_banner("Retention " + ("(dry run)" if not yes else "prune"))
    info(f"Snapshots older than {policy.snapshot_days or '∞'} days → one per day; "
         f"activity older than {policy.events_days or '∞'} days → summarised.")
    if not report.items:
        success("Nothing to prune.")
        return
    for item in report.items:
        span = (f"{item.range_from:%Y-%m-%d} to {item.range_to:%Y-%m-%d}"
                if item.range_from and item.range_to else "")
        console.print(f"  {item.table:<18} {item.book or '-':<28} {item.rows_removed:>8} rows  {span}")
    if yes:
        success(f"Removed {report.total} rows; each range is summarised in retention_log.")
    else:
        tip(f"{report.total} rows would go. Take a backup, then re-run with --yes.")


@retention.command("history")
@_db_option
def history_cmd(db_url: str | None) -> None:
    """Show past prunes and what each one summarised."""
    from trading_ai.storage.retention import history

    store = _engine(db_url)
    try:
        rows = history(store.engine)
    finally:
        store.dispose()
    if not rows:
        info("No prunes yet.")
        return
    for r in rows:
        console.print(f"  {r['at']:%Y-%m-%d %H:%M}  {r['table_name']:<18} {r['book'] or '-':<28} "
                      f"{r['rows_removed']:>8} rows  {r['detail']}")


__all__ = ["export", "gains", "retention", "statement"]
