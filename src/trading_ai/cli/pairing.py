"""
`trading-ai pair` and `trading-ai devices …` — pair phones by QR code and
manage them. Run these on the server; they talk to the same database as the
running engine, so a revoke takes effect on the phone's next request.
"""

from __future__ import annotations

import os

import click

from trading_ai.cli.ui import console, error, info, success, tip, warn

_db_option = click.option("--db", "db_url", default=None, envvar="TRADING_AI_DATABASE_URL",
                          help="Database URL [default: sqlite:///data/trading.db]")


def _registry(db_url: str | None):  # type: ignore[no-untyped-def]
    from trading_ai.api.devices import DeviceRegistry
    from trading_ai.storage import TradingStore

    return DeviceRegistry(TradingStore(db_url).engine)


def render_qr(text: str) -> bool:
    """Print ``text`` as a QR code in the terminal. False if segno isn't installed."""
    try:
        import segno
    except ImportError:
        return False
    # Error level M survives a slightly blurry phone camera; compact halves the height.
    segno.make(text, error="m").terminal(compact=True)
    return True


@click.command("pair")
@click.option("--name", required=True, help='What to call the phone, e.g. "Pixel 9"')
@click.option("--scopes", default="read", show_default=True,
              help="Comma list: read, control (pause/resume/kill), funding (deposit/withdraw)")
@click.option("--url", "public_url", default=None, envvar="TRADING_API_PUBLIC_URL",
              help="HTTPS address the phone uses, e.g. https://box.tail1234.ts.net "
                   "[env TRADING_API_PUBLIC_URL]")
@_db_option
def pair(name: str, scopes: str, public_url: str | None, db_url: str | None) -> None:
    """📱 Pair a phone: prints a one-time QR code (works once, for 5 minutes)."""
    from trading_ai.api.devices import (
        DeviceError,
        format_scopes,
        pairing_uri,
        parse_scopes,
        pins_from_env,
        validate_public_url,
    )

    try:
        parsed = parse_scopes(scopes)
        if not public_url:
            raise DeviceError("Give the phone's address with --url https://<machine>.<tailnet>.ts.net "
                              "(or set TRADING_API_PUBLIC_URL in .env).")
        url = validate_public_url(public_url)
        pins = pins_from_env()
    except DeviceError as exc:
        error(exc.message)
        raise SystemExit(2) from exc

    if "funding" in parsed:
        warn("This phone will be able to request deposits and withdrawals.")
        typed = click.prompt('Type FUNDING to continue', default="", show_default=False)
        if typed.strip() != "FUNDING":
            error("Cancelled: no code was created.")
            raise SystemExit(1)

    code = _registry(db_url).create_pairing_code(name, parsed)
    uri = pairing_uri(url, code.code, pins)

    console.print()
    if not render_qr(uri):
        warn("segno isn't installed, so no QR code: pip install segno")
    console.print()
    info(f"Device : {code.name}   scopes: {format_scopes(code.scopes)}")
    info(f"Server : {url}")
    info(f"Code   : [bold]{code.code}[/bold]   (manual entry in the app)")
    info(f"Expires: {code.expires_at:%H:%M:%S} UTC, and works only once")
    tip("In the app: Pair with a code → Scan QR code. Then check `trading-ai devices list`.")


@click.group("devices")
def devices() -> None:
    """📱 List and revoke paired phones."""


@devices.command("list")
@click.option("--all", "include_revoked", is_flag=True, help="Include revoked devices")
@_db_option
def list_devices(include_revoked: bool, db_url: str | None) -> None:
    """Show paired phones."""
    from rich.table import Table

    from trading_ai.api.devices import format_scopes

    rows = _registry(db_url).list(include_revoked=include_revoked)
    if not rows:
        tip('No paired phones yet: trading-ai pair --name "My phone"')
        return
    t = Table(title="Paired devices")
    for col in ("Id", "Name", "Scopes", "Paired (UTC)", "Last seen (UTC)", "From", "Status"):
        t.add_column(col)
    for d in rows:
        t.add_row(d.device_id, d.name, format_scopes(d.scopes),
                  f"{d.created_at:%Y-%m-%d %H:%M}",
                  f"{d.last_seen_at:%Y-%m-%d %H:%M}" if d.last_seen_at else "-",
                  d.last_ip or "-",
                  "active" if d.active else f"revoked {d.revoked_at:%Y-%m-%d}")
    console.print(t)


@devices.command("revoke")
@click.argument("device_id")
@_db_option
def revoke(device_id: str, db_url: str | None) -> None:
    """Revoke a phone. Its next request gets 401; no restart needed."""
    registry = _registry(db_url)
    if registry.revoke(device_id):
        _audit(db_url, device_id)
        success(f"Revoked {device_id}")
    else:
        error(f"No active device {device_id} (see `trading-ai devices list --all`).")
        raise SystemExit(1)


def _audit(db_url: str | None, device_id: str) -> None:
    from trading_ai.storage import TradingStore
    from trading_ai.storage.audit import AuditLog

    AuditLog(TradingStore(db_url).engine).record(
        "cli", "device.revoke", "ok", target=device_id, user=os.environ.get("USER", "?"))
