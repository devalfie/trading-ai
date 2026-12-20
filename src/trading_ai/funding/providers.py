"""
Where money actually moves.

* ``SimulatedProvider`` — paper trading. Settles at once by changing the
  paper broker's cash. Lets the whole flow (app → API → ledger → engine) run
  end to end with no real money.
* ``ManualProvider`` — a real broker account that has no transfer API, such as
  a normal Alpaca trading account (Alpaca only offers transfers through its
  Broker API for partner firms). The request is recorded and confirmed here,
  then *you* finish it on the broker's website; mark it settled or failed with
  ``trading-ai funding settle|fail``. Nothing is sent anywhere automatically.

A provider for Alpaca's Broker API (``POST /v1/accounts/{id}/transfers``) can
implement the same protocol if you ever get partner access.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from trading_ai.funding.models import BankAccount, Direction, Transfer


class ProviderState(StrEnum):
    PENDING = "pending"
    SETTLED = "settled"
    FAILED = "failed"


@dataclass(frozen=True)
class ProviderResult:
    state: ProviderState
    ref: str | None = None
    reason: str | None = None


class FundingProvider(Protocol):
    name: str
    manual_url: str | None

    def submit(self, transfer: Transfer, bank: BankAccount) -> ProviderResult: ...

    def poll(self, transfer: Transfer) -> ProviderResult: ...


class SimulatedProvider:
    name = "simulated"
    manual_url: str | None = None

    def __init__(self, broker: Any) -> None:
        if not hasattr(broker, "adjust_cash"):
            raise TypeError("SimulatedProvider needs a broker with adjust_cash() (the paper broker)")
        self._broker = broker

    def submit(self, transfer: Transfer, bank: BankAccount) -> ProviderResult:
        dollars = transfer.signed_cents / 100.0
        if transfer.direction == Direction.WITHDRAWAL:
            cash = self._broker.get_account().cash
            if cash + 1e-9 < -dollars:
                return ProviderResult(ProviderState.FAILED, reason="insufficient cash")
        self._broker.adjust_cash(dollars)
        return ProviderResult(ProviderState.SETTLED, ref=f"sim-{transfer.transfer_id[:12]}")

    def poll(self, transfer: Transfer) -> ProviderResult:
        return ProviderResult(ProviderState.SETTLED, ref=transfer.provider_ref)


class ManualProvider:
    name = "manual"

    def __init__(self, manual_url: str | None = "https://app.alpaca.markets/") -> None:
        self.manual_url = manual_url

    def submit(self, transfer: Transfer, bank: BankAccount) -> ProviderResult:
        return ProviderResult(ProviderState.PENDING, ref=f"manual-{transfer.transfer_id[:12]}")

    def poll(self, transfer: Transfer) -> ProviderResult:
        return ProviderResult(ProviderState.PENDING, ref=transfer.provider_ref)
