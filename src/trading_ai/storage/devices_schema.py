"""
Tables for paired phones. Kept in their own MetaData (like the funding tables),
so adding them needs no schema version: ``create_tables`` makes them on first use.

devices        one row per paired phone. Only the SHA-256 of its token is kept.
pairing_codes  one-time codes printed as a QR by ``trading-ai pair``. Only the
               SHA-256 of the code is kept; a code works once, for 5 minutes.
"""

from __future__ import annotations

from sqlalchemy import Column, DateTime, MetaData, String, Table
from sqlalchemy.engine import Engine

metadata = MetaData()


def _ts(name: str, nullable: bool = True) -> Column:  # type: ignore[type-arg]
    return Column(name, DateTime(timezone=True), nullable=nullable)


devices = Table(
    "devices", metadata,
    Column("device_id", String(32), primary_key=True),
    Column("name", String(64), nullable=False),
    Column("scopes", String(64), nullable=False),          # comma list: read,control,funding
    Column("token_sha256", String(64), nullable=False, unique=True),
    _ts("created_at", nullable=False),
    _ts("last_seen_at"),
    Column("last_ip", String(64)),
    _ts("revoked_at"),
)

pairing_codes = Table(
    "pairing_codes", metadata,
    Column("code_sha256", String(64), primary_key=True),
    Column("name", String(64), nullable=False),
    Column("scopes", String(64), nullable=False),
    _ts("created_at", nullable=False),
    _ts("expires_at", nullable=False),
    _ts("used_at"),
    Column("device_id", String(32)),                       # set when redeemed
)


def create_tables(engine: Engine) -> None:
    """Create both tables if they don't exist. Safe to call on every start."""
    metadata.create_all(engine)
