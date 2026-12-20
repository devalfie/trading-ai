"""Decimal helpers: every money total in a report is summed in Decimal, not float."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any

ZERO = Decimal(0)
CENT = Decimal("0.01")


def dec(value: Any) -> Decimal:
    """Exact Decimal for a stored float (via ``str``, so 0.1 stays 0.1), None → 0."""
    if value is None:
        return ZERO
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def cents(value: Decimal) -> Decimal:
    """Round half up to 0.01 (pence or cents)."""
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def fmt(value: Decimal | None) -> str:
    """Two decimal places for CSV/HTML; empty for None."""
    return "" if value is None else f"{cents(value):f}"


def fmt_qty(value: Decimal) -> str:
    """Quantities without trailing zeros (10, 0.5, 0.00012345)."""
    q = value.normalize()
    return f"{q:f}" if q != q.to_integral() else f"{q.to_integral():f}"
