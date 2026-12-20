"""
Deposits and withdrawals, built to be boring and safe.

- Money is integer cents end to end (no floats).
- Withdrawals only go to bank accounts saved on the server (CLI only, never
  from the phone), and only after a cooling-off period.
- Every transfer needs two calls: a request, then a confirmation carrying a
  one-time challenge and the amount typed again.
- Per-transfer, daily and pending-count caps; withdrawals can't exceed cash.
- A double-entry ledger and an append-only audit log record everything.
"""

from trading_ai.funding.models import (
    BankAccount,
    Direction,
    FundingError,
    FundingLimits,
    Transfer,
    TransferStatus,
    format_cents,
    parse_amount,
)
from trading_ai.funding.providers import (
    FundingProvider,
    ManualProvider,
    SimulatedProvider,
)
from trading_ai.funding.service import FundingService
from trading_ai.funding.store import FundingStore

__all__ = [
    "BankAccount",
    "Direction",
    "FundingError",
    "FundingLimits",
    "FundingProvider",
    "FundingService",
    "FundingStore",
    "ManualProvider",
    "SimulatedProvider",
    "Transfer",
    "TransferStatus",
    "format_cents",
    "parse_amount",
]
