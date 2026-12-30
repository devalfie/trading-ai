"""
`trading-ai db` — look after the trading database.

    trading-ai db status     schema version, row counts, newest record
    trading-ai db check      run the invariants (hash chains, ledger, orders, fills)
    trading-ai db new        start again with an empty database (never replaces one)
    trading-ai db drill      disaster-recovery drill on the newest backup

`check` and `drill` exit 1 on any failure, so cron, systemd or the nightly
gate can alert on them.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import click

from trading_ai.cli.ui import error, info, print_banner, success, tip

DB_OPTION = click.option("--db", "db_url", default=None, envvar="TRADING_AI_DATABASE_URL",
                         help="Database URL [default: sqlite:///data/trading.db]")


@click.group()
def db() -> None:
    """🗄️  Database status, invariant checks and disaster-recovery drills."""


def _open(db_url: str | None):  # type: ignore[no-untyped-def]
    from trading_ai.storage import TradingStore
    return TradingStore(db_url)


@db.command("new")
@DB_OPTION
def new(db_url: str | None) -> None:
    """Start again with an empty database, for when the old one is gone for good.

    Only needed if backups exist: a first run creates its database by itself.
    Never replaces a file that is there.
    """
    from trading_ai.storage import TradingStore, resolve_database_url
    from trading_ai.storage.integrity import sqlite_file

    path = sqlite_file(resolve_database_url(db_url))
    if path is None:
        error("This is only for SQLite database files.")
        sys.exit(1)
    if path.exists():
        error(f"{path} exists. Move it to another folder first if you want to start again.")
        sys.exit(1)
    try:
        TradingStore(db_url, start_fresh=True).dispose()
    except Exception as exc:
        error(f"Not created: {exc}")
        sys.exit(1)
    success(f"New empty database: {path}. The backups were kept.")


@db.command("status")
@DB_OPTION
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
def status(db_url: str | None, as_json: bool) -> None:
    """Schema version, row counts and the newest record."""
    from sqlalchemy import func, inspect, select, table
    from sqlalchemy.engine import make_url

    from trading_ai.observability.dbcheck import newest_record
    from trading_ai.storage import schema as s

    store = _open(db_url)
    try:
        with store.engine.connect() as conn:
            names = sorted(inspect(conn).get_table_names())
            counts = {t: int(conn.execute(select(func.count()).select_from(table(t)))
                             .scalar_one()) for t in names}
            version = conn.execute(select(s.schema_info.c.value)
                                   .where(s.schema_info.c.key == "schema_version")
                                   ).scalar_one_or_none()
        newest = newest_record(store.engine, set(names))
    finally:
        store.dispose()
    data = {"database": make_url(store.url).render_as_string(hide_password=True),
            "dialect": store.dialect, "schema_version": int(version or 0),
            "code_schema_version": s.SCHEMA_VERSION,
            "newest_record_at": newest.isoformat() if newest else None, "counts": counts}
    if as_json:
        click.echo(json.dumps(data, indent=2))
        return
    print_banner("Database status")
    info(f"{data['database']} ({store.dialect}), schema v{data['schema_version']}")
    info(f"newest record: {data['newest_record_at'] or 'none'}")
    for t, n in counts.items():
        click.echo(f"  {t:<24} {n:>10,}")


@db.command("check")
@DB_OPTION
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
def check(db_url: str | None, as_json: bool) -> None:
    """Check hash chains, ledger balance, order ids and fills; exit 1 on failure."""
    from trading_ai.observability.dbcheck import check_database

    store = _open(db_url)
    try:
        report = check_database(store.engine)
    finally:
        store.dispose()
    if as_json:
        click.echo(json.dumps(report.to_dict(), indent=2, default=str))
    else:
        print_banner("Database check")
        for c in report.checks:
            (success if c.ok else error)(f"{c.name}: {c.detail}")
        if not report.ok:
            tip("See docs/disaster-recovery.md: restore the last good backup into a scratch "
                "copy and compare the rows reported.")
    if not report.ok:
        raise SystemExit(1)


def _drill_module() -> ModuleType:
    """scripts/dr_drill.py from the repo checkout or the Docker image (/app/scripts)."""
    here = Path(__file__).resolve()
    candidates = [Path.cwd() / "scripts" / "dr_drill.py", here.parents[3] / "scripts" / "dr_drill.py",
                  Path("/app/scripts/dr_drill.py")]
    for path in candidates:
        if path.is_file():
            name = "trading_ai_dr_drill_script"
            if name in sys.modules:
                return sys.modules[name]
            spec = importlib.util.spec_from_file_location(name, path)
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
            return module
    raise click.ClickException("scripts/dr_drill.py not found; run from the trading-ai folder.")


@db.command("drill")
@DB_OPTION
@click.option("--dir", "backup_dir", default=None, envvar="TRADING_AI_BACKUP_DIR",
              help="Backup folder [default: data/backups]")
@click.option("--backup", default=None, help="Backup file to drill [default: newest]")
@click.option("--max-age-hours", type=float, default=None,
              help="Fail if the backup is older than this [default: 26]")
@click.option("--scratch-url", default=None, envvar="TRADING_AI_DRILL_SCRATCH_URL",
              help="Postgres server for the scratch database")
@click.option("--no-notify", is_flag=True, help="Don't send the ntfy alert")
def drill(db_url: str | None, backup_dir: str | None, backup: str | None,
          max_age_hours: float | None, scratch_url: str | None, no_notify: bool) -> None:
    """Restore the newest backup into a scratch copy and check it; exit 1 on failure."""
    mod = _drill_module()
    argv = []
    if db_url:
        argv += ["--db", db_url]
    if backup_dir:
        argv += ["--dir", backup_dir]
    if max_age_hours is not None:
        argv += ["--max-age-hours", str(max_age_hours)]
    if scratch_url:
        argv += ["--scratch-url", scratch_url]
    if no_notify:
        argv.append("--no-notify")
    argv.append("run")
    if backup:
        argv += ["--backup", backup]
    code = mod.main(argv)
    if code:
        raise SystemExit(code)
