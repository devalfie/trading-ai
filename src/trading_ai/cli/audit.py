"""
`trading-ai audit verify` — check the hash chains on the audit log and on
every book's activity history. Exits 1 if any chain is broken, so it can run
from cron or the nightly backup and alert on tampering or corruption.
"""

from __future__ import annotations

import click

from trading_ai.cli.ui import error, info, print_banner, success, tip


@click.group()
def audit() -> None:
    """🔏 Tamper-evident audit log and activity history."""


@audit.command("verify")
@click.option("--db", "db_url", default=None, envvar="TRADING_AI_DATABASE_URL",
              help="Database URL [default: sqlite:///data/trading.db]")
@click.option("--book", default=None, help="Only check this book's activity history")
def verify(db_url: str | None, book: str | None) -> None:
    """Verify every hash chain; exit 1 if any row was changed, removed or reordered."""
    from trading_ai.storage import TradingStore
    from trading_ai.storage.chain import verify_audit_log
    from trading_ai.storage.events import EventStore, books

    store = TradingStore(db_url)
    print_banner("Audit verify")
    results = [("audit log", verify_audit_log(store.engine))]
    for b in ([book] if book else books(store.engine)):
        results.append((f"activity [{b}]", EventStore(store.engine, b).verify()))
    store.dispose()

    broken = False
    for name, report in results:
        if report.ok:
            success(f"{name}: {report.summary()}")
        else:
            broken = True
            error(f"{name}: {report.summary()}")
    if broken:
        tip("Restore the database from the last good backup and compare the rows around "
            "the one reported.")
        raise SystemExit(1)
    info("Keep the head hashes somewhere else (e.g. with your backups) to also catch "
         "deletion of the newest rows.")
