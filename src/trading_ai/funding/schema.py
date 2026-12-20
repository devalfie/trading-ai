"""
Funding tables. Kept in their own MetaData so adding them doesn't change
the trading-history schema version; created on first use.

funding_bank_accounts  saved withdrawal/deposit accounts (label + last 4 only)
funding_transfers      one row per deposit/withdrawal request
funding_ledger         double-entry postings; every txn sums to zero
audit_log              append-only record of every funding and control action

Transfers and ledger postings belong to a *book* (schema v6), the same key
the trading tables use (``alpaca:<account id>``, ``paper:<name>``), so two
books in one database never see each other's deposits and withdrawals.
Bank accounts and the audit log are shared: they describe the owner, not
an account.
"""

from __future__ import annotations

from sqlalchemy import BigInteger, Boolean, Column, DateTime, Integer, MetaData, String, Table, Text

metadata = MetaData()


def _ts(name: str, nullable: bool = True) -> Column:  # type: ignore[type-arg]
    return Column(name, DateTime(timezone=True), nullable=nullable)


bank_accounts = Table(
    "funding_bank_accounts", metadata,
    Column("account_id", String(64), primary_key=True),
    Column("label", String(64), nullable=False),
    Column("last4", String(4), nullable=False),
    Column("provider_ref", String(128)),     # e.g. Alpaca ACH relationship id; never a full number
    _ts("created_at", nullable=False),
    _ts("withdrawals_allowed_from", nullable=False),
    Column("active", Boolean, nullable=False, default=True),
)

transfers = Table(
    "funding_transfers", metadata,
    Column("transfer_id", String(64), primary_key=True),
    Column("direction", String(16), nullable=False),
    Column("amount_cents", BigInteger, nullable=False),
    Column("currency", String(8), nullable=False, default="USD"),
    Column("bank_account_id", String(64), nullable=False, index=True),
    Column("status", String(32), nullable=False, index=True),
    Column("idempotency_key", String(128), nullable=False, unique=True),
    Column("challenge_hash", String(128)),
    _ts("challenge_expires_at"),
    Column("confirm_attempts", Integer, nullable=False, default=0),
    Column("provider", String(32), nullable=False),
    Column("provider_ref", String(128)),
    Column("failure_reason", Text),
    Column("requested_via", String(32), nullable=False),
    Column("settled_by", String(16)),                 # manual | auto (schema v5, funding/matcher.py)
    Column("matched_activity_id", String(128)),   # broker activity that settled it (unique index: matcher.py)
    Column("book", String(128), index=True),      # schema v6 (funding/books.py); NULL = not yet assigned
    _ts("created_at", nullable=False),
    _ts("updated_at", nullable=False),
)

ledger = Table(
    "funding_ledger", metadata,
    Column("entry_id", Integer, primary_key=True, autoincrement=True),
    Column("txn_id", String(96), nullable=False, index=True),
    Column("account", String(96), nullable=False, index=True),
    Column("amount_cents", BigInteger, nullable=False),   # signed
    Column("transfer_id", String(64), index=True),
    Column("memo", Text, default=""),
    Column("book", String(128), index=True),      # schema v6, same as the transfer's
    _ts("created_at", nullable=False),
)

audit_log = Table(
    "audit_log", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    _ts("at", nullable=False),
    Column("actor", String(64), nullable=False),      # phone-read | phone-control | phone-funding | cli | engine
    Column("action", String(64), nullable=False, index=True),
    Column("target", String(128)),
    Column("result", String(16), nullable=False),     # ok | refused | error
    Column("detail", Text, default=""),               # JSON
    Column("prev_hash", String(64)),                  # hash chain (schema v4, storage/chain.py)
    Column("hash", String(64)),
)
