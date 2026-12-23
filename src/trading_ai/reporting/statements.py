"""
Account statements: what happened to one book's money over a period.

The statement reconciles by construction, and says how well:

    opening equity
  + deposits − withdrawals          (funding ledger)
  + realised P&L, net of fees       (closed trades, average-cost pairing as the broker shows)
  + change in unrealised P&L        (from balance snapshots)
  + unexplained difference          (should be ~0; non-zero means missing data)
  = closing equity

Money is summed in Decimal from the stored values and rounded to cents only
for display. Equity comes from the balance snapshots the engine records each
cycle: opening = last snapshot at or before the start, closing = last one
before the end.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.engine import Engine

from trading_ai.reporting import sources
from trading_ai.reporting.money import ZERO, dec
from trading_ai.reporting.periods import Period, months_between
from trading_ai.storage.recorder import TradeLedger

DISCLAIMER = ("For information only, not tax or financial advice. Figures come from the "
              "trading-ai database and may differ from your broker's official statements.")


@dataclass
class PositionLine:
    symbol: str
    side: str
    quantity: Decimal
    avg_price: Decimal


@dataclass
class Statement:
    book: str
    period: Period
    currency: str = "USD"
    opening_equity: Decimal | None = None
    opening_at: datetime | None = None
    closing_equity: Decimal | None = None
    closing_at: datetime | None = None
    opening_cash: Decimal | None = None
    closing_cash: Decimal | None = None
    deposits: Decimal = ZERO
    withdrawals: Decimal = ZERO
    realised_gross: Decimal = ZERO
    realised_net: Decimal = ZERO
    interest: Decimal = ZERO           # earned on idle cash, not by trading
    dividends: Decimal = ZERO
    fees: Decimal = ZERO               # commission on fills dated in the period
    unrealised_start: Decimal = ZERO
    unrealised_end: Decimal = ZERO
    trade_count: int = 0
    wins: int = 0
    losses: int = 0
    fill_count: int = 0
    trades: list[dict[str, Any]] = field(default_factory=list)
    transfers: list[dict[str, Any]] = field(default_factory=list)
    positions: list[PositionLine] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def net_flows(self) -> Decimal:
        return self.deposits - self.withdrawals

    @property
    def unrealised_change(self) -> Decimal:
        return self.unrealised_end - self.unrealised_start

    @property
    def change(self) -> Decimal | None:
        """Investment result: equity change not explained by deposits/withdrawals."""
        if self.opening_equity is None or self.closing_equity is None:
            return None
        return self.closing_equity - self.opening_equity - self.net_flows

    @property
    def unexplained(self) -> Decimal | None:
        c = self.change
        if c is None:
            return None
        return c - self.realised_net - self.unrealised_change - self.interest - self.dividends

    @property
    def reconciles(self) -> bool:
        """True when the unexplained difference is under one cent."""
        u = self.unexplained
        return u is not None and abs(u) < Decimal("0.01")


def build_statement(engine: Engine, book: str, period: Period, *,
                    include_funding: bool = True) -> Statement:
    st = Statement(book, period)
    start, end = period.start, period.end

    # Equity: last snapshot at/before start; else the first one inside the period.
    opening = sources.snapshot_at_or_before(engine, book, start)
    if opening is None:
        opening = sources.first_snapshot_between(engine, book, start, end)
        if opening is not None:
            st.warnings.append("No balance before the period: opening equity is the first "
                               f"balance recorded in it ({opening['timestamp']:%Y-%m-%d %H:%M} UTC).")
    closing = sources.snapshot_at_or_before(engine, book, end, strict=True)
    if opening is not None:
        st.opening_equity, st.opening_cash = dec(opening["equity"]), dec(opening["cash"])
        st.opening_at = opening["timestamp"]
        st.unrealised_start = dec(opening.get("unrealised_pnl"))
        st.currency = opening.get("currency") or st.currency
    if closing is not None:
        st.closing_equity, st.closing_cash = dec(closing["equity"]), dec(closing["cash"])
        st.closing_at = closing["timestamp"]
        st.unrealised_end = dec(closing.get("unrealised_pnl"))
        if closing["timestamp"] < start:
            st.warnings.append("No balance recorded during the period: closing equity is the "
                               "last balance before it.")
    if opening is None and closing is None:
        st.warnings.append("No balance snapshots for this book: equity and reconciliation unavailable.")

    # Funding flows, same timing rule the engine and analytics use.
    if include_funding:
        for t in sources.transfers(engine, book):
            at = sources.flow_time(t)
            if at is None or not period.contains(at):
                continue
            amount = Decimal(int(t["amount_cents"])) / 100
            if t["direction"] == "deposit":
                st.deposits += amount
            else:
                st.withdrawals += amount
            st.transfers.append({**t, "flow_at": at, "amount": amount})

    # Realised P&L from closed trades.
    st.trades = sources.trades_between(engine, book, start, end)
    for t in st.trades:
        net = dec(t["net_pnl"])
        st.realised_net += net
        st.realised_gross += dec(t["gross_pnl"])
        st.wins += net > 0
        st.losses += net < 0
    st.trade_count = len(st.trades)

    for row in sources.income_between(engine, book, start, end):
        # Already inside the opening balance when recorded before it.
        if st.opening_at is not None and row["timestamp"] <= st.opening_at:
            continue
        if row["source"] == "interest":
            st.interest += dec(row["amount"])
        else:
            st.dividends += dec(row["amount"])

    fills = sources.fills_between(engine, book, start, end)
    st.fill_count = len(fills)
    st.fees = sum((dec(f["commission"]) for f in fills), ZERO)

    # Positions at the end: replay fills with the same ledger the recorder uses.
    ledger = TradeLedger()
    for f in sources.fills_until(engine, book, end):
        ledger.apply(f)
    st.positions = [PositionLine(sym, "long" if lot.side == "buy" else "short",
                                 dec(lot.quantity), dec(lot.avg_price))
                    for sym, lot in sorted(ledger.lots.items()) if lot.quantity > 1e-9]

    if st.unexplained is not None and not st.reconciles:
        st.warnings.append(f"Unexplained difference of {st.unexplained:.2f}: some trades, "
                           "transfers or balances are missing for this period.")
    return st


def available_months(engine: Engine, book: str, tz: str = "UTC") -> list[Period]:
    """Months with activity for a book, newest first (for statement lists)."""
    first, last = sources.activity_months(engine, book)
    if first is None or last is None:
        return []
    from zoneinfo import ZoneInfo
    zone = ZoneInfo(tz)
    return list(reversed(months_between(first.astimezone(zone).date(),
                                        last.astimezone(zone).date(), tz)))
