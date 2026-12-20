"""
Exchange rates for reports in a currency other than the account's.

UK capital gains must be worked out in sterling: each acquisition cost at the
rate on its date and each disposal at the rate on its date. The broker account
is in USD, so the UK report needs USD→GBP rates.

Rates are quoted the HMRC way: **units of the account currency per 1 unit of
the report currency** (e.g. 1.27 USD per £1). Supply them as a CSV file with
``date,rate`` rows (``2026-04-06,1.2731``); the rate for a date is the latest
row on or before it. HMRC publishes monthly rates (one row per month start
works) and accepts any consistent, reasonable source such as Bank of England
daily spot rates.
"""

from __future__ import annotations

import csv
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from trading_ai.reporting.money import dec


class FxError(ValueError):
    pass


class FxRates:
    """Converts account-currency amounts into the report currency."""

    account_currency: str = "USD"
    report_currency: str = "USD"
    source: str = "none"

    def rate(self, on: date) -> Decimal:  # account units per 1 report unit
        raise NotImplementedError

    def convert(self, amount: Decimal, on: date) -> Decimal:
        return amount / self.rate(on)

    @property
    def is_identity(self) -> bool:
        return self.account_currency == self.report_currency


@dataclass
class IdentityRates(FxRates):
    """No conversion: the report stays in the account currency."""

    account_currency: str = "USD"
    report_currency: str = "USD"
    source: str = "none"

    def rate(self, on: date) -> Decimal:
        return Decimal(1)


@dataclass
class ConstantRate(FxRates):
    """One rate for every date. Fine for a quick estimate, not for a tax return."""

    value: Decimal = Decimal(1)
    account_currency: str = "USD"
    report_currency: str = "GBP"
    source: str = "constant"

    def __post_init__(self) -> None:
        if self.value <= 0:
            raise FxError("exchange rate must be positive")
        self.source = f"constant {self.value} {self.account_currency} per 1 {self.report_currency}"

    def rate(self, on: date) -> Decimal:
        return self.value


class TableRates(FxRates):
    """Dated rates; the rate for a day is the latest one on or before it."""

    def __init__(self, rows: dict[date, Decimal], *, account_currency: str = "USD",
                 report_currency: str = "GBP", source: str = "table") -> None:
        if not rows:
            raise FxError("no exchange rates given")
        if any(v <= 0 for v in rows.values()):
            raise FxError("exchange rates must be positive")
        self._dates = sorted(rows)
        self._rows = rows
        self.account_currency = account_currency
        self.report_currency = report_currency
        self.source = source

    def rate(self, on: date) -> Decimal:
        i = bisect_right(self._dates, on)
        if i == 0:
            raise FxError(f"no {self.account_currency}/{self.report_currency} rate on or before "
                          f"{on} (first rate is {self._dates[0]})")
        return self._rows[self._dates[i - 1]]

    @classmethod
    def from_csv(cls, path: str | Path, *, account_currency: str = "USD",
                 report_currency: str = "GBP") -> TableRates:
        rows: dict[date, Decimal] = {}
        with open(path, newline="", encoding="utf-8-sig") as fh:
            for n, rec in enumerate(csv.reader(fh), start=1):
                if not rec or not rec[0].strip() or rec[0].strip().startswith("#"):
                    continue
                try:
                    rows[date.fromisoformat(rec[0].strip())] = dec(rec[1].strip())
                except (ValueError, IndexError, InvalidOperation):
                    if n == 1:
                        continue   # header row
                    raise FxError(f"{path}:{n}: expected 'YYYY-MM-DD,rate', got {rec!r}") from None
        return cls(rows, account_currency=account_currency, report_currency=report_currency,
                   source=f"file {Path(path).name}")
