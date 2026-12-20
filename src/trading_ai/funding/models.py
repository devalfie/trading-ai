"""Funding value types, limits and money parsing."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

ENV_PREFIX = "TRADING_FUNDING_"


class FundingError(Exception):
    """A transfer was refused. ``code`` is stable and safe to show the app."""

    def __init__(self, code: str, message: str, http_status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


class Direction(StrEnum):
    DEPOSIT = "deposit"
    WITHDRAWAL = "withdrawal"


class TransferStatus(StrEnum):
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    SUBMITTED = "submitted"        # handed to the provider, money in flight
    SETTLED = "settled"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"            # confirmation never arrived

    @property
    def is_final(self) -> bool:
        return self in (TransferStatus.SETTLED, TransferStatus.FAILED,
                        TransferStatus.CANCELLED, TransferStatus.EXPIRED)


def parse_amount(value: Any) -> int:
    """'12.34' / 12.34 / Decimal → 1234 cents. Refuses negatives, zero and sub-cent values."""
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise FundingError("invalid_amount", f"not a valid amount: {value!r}") from exc
    if not d.is_finite() or d <= 0:
        raise FundingError("invalid_amount", "amount must be greater than zero")
    if d != d.quantize(Decimal("0.01")):
        raise FundingError("invalid_amount", "amount can't have more than 2 decimal places")
    return int((d * 100).to_integral_value(rounding=ROUND_HALF_UP))


def format_cents(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    return f"{sign}{abs(cents) // 100:,}.{abs(cents) % 100:02d}"


def cents_to_float(cents: int) -> float:
    return cents / 100.0


@dataclass(frozen=True)
class FundingLimits:
    max_deposit_cents: int = 1_000_000             # 10,000.00 per deposit
    max_withdrawal_cents: int = 100_000            # 1,000.00 per withdrawal
    max_daily_withdrawal_cents: int = 250_000      # 2,500.00 per UTC day
    cooling_off_hours: float = 48.0                # new bank account → first withdrawal
    max_pending: int = 3                           # unconfirmed + in-flight transfers
    challenge_ttl_seconds: int = 300               # time to confirm a request

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> FundingLimits:
        """
        Amount limits are given in currency units, e.g.
        TRADING_FUNDING_MAX_WITHDRAWAL=500  TRADING_FUNDING_COOLING_OFF_HOURS=72
        """
        env = dict(os.environ) if env is None else env
        names = {
            "MAX_DEPOSIT": "max_deposit_cents",
            "MAX_WITHDRAWAL": "max_withdrawal_cents",
            "MAX_DAILY_WITHDRAWAL": "max_daily_withdrawal_cents",
        }
        kwargs: dict[str, Any] = {}
        for env_name, field_name in names.items():
            raw = env.get(ENV_PREFIX + env_name, "").strip()
            if raw:
                kwargs[field_name] = parse_amount(raw)
        if raw := env.get(ENV_PREFIX + "COOLING_OFF_HOURS", "").strip():
            kwargs["cooling_off_hours"] = float(raw)
        if raw := env.get(ENV_PREFIX + "MAX_PENDING", "").strip():
            kwargs["max_pending"] = int(raw)
        return cls(**kwargs)

    def as_dict(self) -> dict[str, Any]:
        return {
            "max_deposit": cents_to_float(self.max_deposit_cents),
            "max_withdrawal": cents_to_float(self.max_withdrawal_cents),
            "max_daily_withdrawal": cents_to_float(self.max_daily_withdrawal_cents),
            "cooling_off_hours": self.cooling_off_hours,
            "max_pending": self.max_pending,
            "challenge_ttl_seconds": self.challenge_ttl_seconds,
        }


@dataclass(frozen=True)
class BankAccount:
    account_id: str
    label: str
    last4: str
    provider_ref: str | None
    created_at: datetime
    withdrawals_allowed_from: datetime
    active: bool


@dataclass(frozen=True)
class Transfer:
    transfer_id: str
    direction: Direction
    amount_cents: int
    currency: str
    bank_account_id: str
    status: TransferStatus
    idempotency_key: str
    created_at: datetime
    updated_at: datetime
    challenge_expires_at: datetime | None
    provider: str
    provider_ref: str | None
    failure_reason: str | None
    requested_via: str
    settled_by: str | None = None            # manual | auto
    matched_activity_id: str | None = None   # broker activity that settled it (auto only)
    book: str | None = None                  # schema v6; None only for rows not yet assigned

    @property
    def signed_cents(self) -> int:
        """Effect on account cash: deposits +, withdrawals −."""
        return self.amount_cents if self.direction == Direction.DEPOSIT else -self.amount_cents
