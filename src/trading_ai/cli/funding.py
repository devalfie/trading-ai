"""
`trading-ai funding …` — server-side funding administration.

Bank accounts can only be added here, on the server, never from the phone:
a stolen phone (or leaked funding token) can only send money to accounts you
already saved, and only after their cooling-off period.
"""

from __future__ import annotations

import click

from trading_ai.cli.ui import console, error, info, print_banner, success, tip, warn


def _service(db_url: str | None):  # type: ignore[no-untyped-def]
    from trading_ai.funding import FundingLimits, FundingService, FundingStore, ManualProvider
    from trading_ai.storage import TradingStore

    store = TradingStore(db_url)
    # Admin commands never move money themselves; the provider here only
    # matters for labelling. Cash isn't needed for settle/fail/list.
    return FundingService(FundingStore(store.engine), ManualProvider(),
                          available_cash=lambda: 0.0, limits=FundingLimits.from_env())


_db_option = click.option("--db", "db_url", default=None, envvar="TRADING_AI_DATABASE_URL",
                          help="Database URL [default: sqlite:///data/trading.db]")


@click.group()
def funding() -> None:
    """💸 Saved bank accounts, deposits and withdrawals."""


@funding.command("add-account")
@click.option("--label", required=True, help='Your name for it, e.g. "Monzo current"')
@click.option("--last4", required=True, help="Last 4 digits of the account number (only these are stored)")
@click.option("--ref", "provider_ref", default=None,
              help="Broker-side id for this bank link, if your broker gives one")
@_db_option
def add_account(label: str, last4: str, provider_ref: str | None, db_url: str | None) -> None:
    """Save a bank account the phone may send withdrawals to."""
    from trading_ai.funding import FundingError

    svc = _service(db_url)
    try:
        acct = svc.add_bank_account(label, last4, provider_ref)
    except FundingError as exc:
        error(exc.message)
        raise SystemExit(1) from exc
    success(f"Saved {acct.label} ••{acct.last4} as {acct.account_id}")
    info(f"Withdrawals to it are allowed from {acct.withdrawals_allowed_from:%Y-%m-%d %H:%M} UTC "
         f"(cooling-off {svc.limits.cooling_off_hours:g}h).")


@funding.command("disable-account")
@click.argument("account_id")
@_db_option
def disable_account(account_id: str, db_url: str | None) -> None:
    """Stop all transfers to/from a saved bank account."""
    _service(db_url).disable_bank_account(account_id)
    success(f"Disabled {account_id}")


@funding.command("accounts")
@_db_option
def accounts(db_url: str | None) -> None:
    """List saved bank accounts."""
    from rich.table import Table

    rows = _service(db_url).store.list_bank_accounts(include_inactive=True)
    if not rows:
        tip("No bank accounts yet: trading-ai funding add-account --label ... --last4 1234")
        return
    t = Table(title="Bank accounts")
    for col in ("Id", "Label", "Last 4", "Withdrawals from (UTC)", "Active"):
        t.add_column(col)
    for a in rows:
        t.add_row(a.account_id, a.label, a.last4,
                  f"{a.withdrawals_allowed_from:%Y-%m-%d %H:%M}", "yes" if a.active else "no")
    console.print(t)


@funding.command("transfers")
@click.option("--limit", default=30, show_default=True)
@_db_option
def transfers(limit: int, db_url: str | None) -> None:
    """List recent deposits and withdrawals."""
    from rich.table import Table

    from trading_ai.funding import format_cents

    svc = _service(db_url)
    svc.expire_stale()
    rows = svc.store.list_transfers(limit)
    print_banner("Transfers")
    if not rows:
        tip("No transfers yet.")
        return
    t = Table()
    for col in ("Id", "Created (UTC)", "Type", "Amount", "Account", "Status", "Note"):
        t.add_column(col)
    for r in rows:
        t.add_row(r.transfer_id, f"{r.created_at:%Y-%m-%d %H:%M}", r.direction.value,
                  format_cents(r.amount_cents), r.bank_account_id, r.status.value,
                  r.failure_reason or "")
    console.print(t)


@funding.command("settle")
@click.argument("transfer_id")
@_db_option
def settle(transfer_id: str, db_url: str | None) -> None:
    """Mark a manual transfer as arrived (after you completed it on the broker's site)."""
    t = _service(db_url).mark_settled(transfer_id)
    success(f"{t.transfer_id} is {t.status.value}")


@funding.command("fail")
@click.argument("transfer_id")
@click.option("--reason", required=True)
@_db_option
def fail(transfer_id: str, reason: str, db_url: str | None) -> None:
    """Mark a manual transfer as failed (it didn't happen)."""
    t = _service(db_url).mark_failed(transfer_id, reason)
    warn(f"{t.transfer_id} is {t.status.value}: {reason}")


@funding.command("audit")
@click.option("--limit", default=50, show_default=True)
@_db_option
def audit(limit: int, db_url: str | None) -> None:
    """Show the append-only audit log."""
    from rich.table import Table

    rows = _service(db_url).store.audit_entries(limit)
    t = Table(title="Audit log (newest first)")
    for col in ("At (UTC)", "Actor", "Action", "Target", "Result", "Detail"):
        t.add_column(col)
    for r in rows:
        t.add_row(f"{r['at']:%Y-%m-%d %H:%M:%S}", r["actor"], r["action"], r["target"] or "",
                  r["result"], ", ".join(f"{k}={v}" for k, v in r["detail"].items()))
    console.print(t)
