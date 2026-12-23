"""
Realised gains by lot, from the stored fills.

Two rule sets, both pure functions of a fill list (nothing is stored, so the
lots can always be rebuilt from ``fills``):

``fifo_gains``
    First in, first out, per symbol, in the account currency. This is the
    generic export and the US (Form 8949-style) view: each line says whether
    the holding was short- or long-term (held more than one year) and flags a
    possible wash sale (a loss with a buy of the same symbol within 30 days
    either side). The flag is informational; no basis adjustment is made.

``uk_gains``
    HMRC share matching (TCGA 1992 s104-s106A; HMRC manual CG51550+), in
    sterling. Each disposal is matched, in order, with:

    1. acquisitions on the **same day** (all same-day buys count as one, and
       all same-day sells count as one disposal);
    2. acquisitions in the **next 30 days**, earliest first ("bed and
       breakfast" rule), with earlier disposals taking priority;
    3. the **Section 104 pool**: every other acquisition, at average cost.

    Costs include buying commission; proceeds are net of selling commission.
    Each acquisition is converted to GBP at its own date's rate and each
    disposal at its own date's rate.

    Not handled (flagged instead): a sale with nothing left to match (a short
    sale held past 30 days, or shares bought before the records start) is
    reported with zero cost and a warning.

All output is for information, not tax advice.
"""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from trading_ai.reporting.fx import FxRates, IdentityRates
from trading_ai.reporting.money import ZERO, cents, dec

_TINY = Decimal("1e-12")
UK_TZ = "Europe/London"
US_TZ = "America/New_York"


@dataclass(frozen=True)
class TaxFill:
    symbol: str
    side: str            # "buy" | "sell"
    quantity: Decimal
    price: Decimal
    commission: Decimal
    timestamp: datetime
    fill_id: str = ""
    split: bool = False  # a stock split: ``quantity`` is the change in share count
    book: str = ""

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> TaxFill:
        side = str(row["side"]).lower()
        if side not in ("buy", "sell"):
            raise ValueError(f"fill {row.get('fill_id')}: unknown side {row['side']!r}")
        return cls(symbol=row["symbol"], side=side, quantity=dec(row["quantity"]),
                   price=dec(row["price"]), commission=dec(row.get("commission")),
                   timestamp=row["timestamp"], fill_id=str(row.get("fill_id", "")),
                   split=str(row.get("order_id") or "").startswith("split:"),
                   book=str(row.get("book") or ""))


@dataclass(frozen=True)
class GainLine:
    """One matched slice of a disposal. Money is rounded to 0.01 per line."""

    symbol: str
    disposed: date
    acquired: date | None      # None for the Section 104 pool / unmatched
    rule: str                  # fifo | same-day | 30-day | s104 | unmatched
    quantity: Decimal
    proceeds: Decimal
    cost: Decimal
    term: str = ""             # short | long (US view only)
    wash_sale: bool = False
    note: str = ""

    @property
    def gain(self) -> Decimal:
        return self.proceeds - self.cost


@dataclass
class GainsReport:
    rules: str                     # "fifo" | "uk"
    start: date
    end: date                      # inclusive
    currency: str
    fx_source: str
    timezone: str
    lines: list[GainLine] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def disposals(self) -> dict[tuple[str, date], Decimal]:
        """Gain per disposal (symbol, day), the unit HMRC counts on SA108."""
        out: dict[tuple[str, date], Decimal] = defaultdict(lambda: ZERO)
        for ln in self.lines:
            out[(ln.symbol, ln.disposed)] += ln.gain
        return dict(out)

    def totals(self) -> dict[str, Decimal | int]:
        per = self.disposals()
        t: dict[str, Decimal | int] = {
            "disposals": len(per),
            "proceeds": sum((ln.proceeds for ln in self.lines), ZERO),
            "costs": sum((ln.cost for ln in self.lines), ZERO),
            "gains": sum((g for g in per.values() if g > 0), ZERO),
            "losses": sum((-g for g in per.values() if g < 0), ZERO),
        }
        t["net"] = t["gains"] - t["losses"]  # type: ignore[operator]
        if self.rules == "fifo":
            for term in ("short", "long"):
                t[f"net_{term}_term"] = sum((ln.gain for ln in self.lines if ln.term == term), ZERO)
        return t


def _local_date(ts: datetime, tz: ZoneInfo) -> date:
    """Calendar date in ``tz``. Naive timestamps are UTC (that is how SQLite returns them)."""
    return (ts if ts.tzinfo else ts.replace(tzinfo=UTC)).astimezone(tz).date()


def _one_year_after(d: date) -> date:
    try:
        return d.replace(year=d.year + 1)
    except ValueError:            # 29 Feb → 1 Mar
        return d.replace(year=d.year + 1, month=3, day=1)


def _in_period(d: date, start: date, end: date) -> bool:
    return start <= d <= end


def restate_splits(fills: list[TaxFill]) -> list[TaxFill]:
    """
    Every fill in today's share units, oldest first, with the split markers gone.
    A split changes share counts but no money, so earlier fills are multiplied by
    the ratio and their price divided by it. That leaves every cost and proceed
    as it was, for FIFO and for UK matching alike.
    """
    out: list[TaxFill] = []
    for f in sorted(fills, key=lambda f: (f.timestamp, f.fill_id)):
        if not f.split:
            out.append(f)
            continue
        same = [i for i, p in enumerate(out) if (p.book, p.symbol) == (f.book, f.symbol)]
        held = sum((out[i].quantity if out[i].side == "buy" else -out[i].quantity
                    for i in same), ZERO)
        change = f.quantity if f.side == "buy" else -f.quantity
        if abs(held) <= _TINY:
            continue
        ratio = (held + change) / held
        for i in same:
            out[i] = replace(out[i], quantity=out[i].quantity * ratio,
                             price=out[i].price / ratio)
    return out


# ── FIFO (generic / US) ──────────────────────────────────────

@dataclass
class _Lot:
    qty: Decimal
    unit: Decimal        # cost per unit (long) or net proceeds per unit (short), incl. commission
    opened: date
    fill_id: str


def fifo_gains(fills: list[TaxFill], start: date, end: date, *, tz: str = US_TZ,
               currency: str = "USD") -> GainsReport:
    zone = ZoneInfo(tz)
    rep = GainsReport("fifo", start, end, currency, "none", tz)
    longs: dict[str, deque[_Lot]] = defaultdict(deque)
    shorts: dict[str, deque[_Lot]] = defaultdict(deque)
    buys: dict[str, list[tuple[date, str]]] = defaultdict(list)
    raw: list[tuple[GainLine, str]] = []   # with the opening fill id, for wash-sale checks

    ordered = restate_splits(fills)
    for f in ordered:
        if f.side == "buy":
            buys[f.symbol].append((_local_date(f.timestamp, zone), f.fill_id))

    for f in ordered:
        if f.quantity <= 0:
            continue
        day = _local_date(f.timestamp, zone)
        remaining = f.quantity
        unit_comm = f.commission / f.quantity
        closing, opening = (shorts, longs) if f.side == "buy" else (longs, shorts)
        book = closing[f.symbol]
        while remaining > _TINY and book:
            lot = book[0]
            m = min(remaining, lot.qty)
            if f.side == "sell":    # closing a long
                proceeds, cost = m * (f.price - unit_comm), m * lot.unit
                long_term = day > _one_year_after(lot.opened)
                line = GainLine(f.symbol, day, lot.opened, "fifo", m, cents(proceeds), cents(cost),
                                "long" if long_term else "short")
            else:                   # buying back a short
                proceeds, cost = m * lot.unit, m * (f.price + unit_comm)
                line = GainLine(f.symbol, day, lot.opened, "fifo", m, cents(proceeds), cents(cost),
                                "short", note="short sale")
            raw.append((line, lot.fill_id))
            lot.qty -= m
            remaining -= m
            if lot.qty <= _TINY:
                book.popleft()
        if remaining > _TINY:
            unit = f.price + unit_comm if f.side == "buy" else f.price - unit_comm
            opening[f.symbol].append(_Lot(remaining, unit, day, f.fill_id))

    for line, opened_by in raw:
        if not _in_period(line.disposed, start, end):
            continue
        if line.gain < 0 and line.note != "short sale":
            window = (line.disposed - timedelta(days=30), line.disposed + timedelta(days=30))
            if any(window[0] <= d <= window[1] and fid != opened_by for d, fid in buys[line.symbol]):
                line = GainLine(**{**line.__dict__, "wash_sale": True,
                                   "note": "possible wash sale: bought again within 30 days"})
        rep.lines.append(line)
    rep.lines.sort(key=lambda ln: (ln.disposed, ln.symbol))
    return rep


# ── UK share matching ────────────────────────────────────────

@dataclass
class _Day:
    bq: Decimal = ZERO     # acquired quantity
    bc: Decimal = ZERO     # acquisition cost (report currency, incl. commission)
    sq: Decimal = ZERO     # disposed quantity
    sp: Decimal = ZERO     # disposal proceeds (report currency, net of commission)


@dataclass
class _Match:
    disposed: date
    acquired: date | None
    rule: str
    qty: Decimal
    proceeds: Decimal
    cost: Decimal


def _take(day: _Day, qty: Decimal, which: str) -> Decimal:
    """Remove ``qty`` from a day's buys ('b') or sells ('s'); return the money that goes with it."""
    if which == "b":
        money = day.bc * qty / day.bq
        day.bq -= qty
        day.bc -= money
    else:
        money = day.sp * qty / day.sq
        day.sq -= qty
        day.sp -= money
    return money


def _uk_symbol(days: dict[date, _Day]) -> tuple[list[_Match], Decimal, Decimal]:
    """Match one symbol's disposals; return the matches and the pool left (qty, cost)."""
    order = sorted(days)
    out: list[_Match] = []
    # 1. same day
    for d in order:
        day = days[d]
        m = min(day.bq, day.sq)
        if m > _TINY:
            p, c = _take(day, m, "s"), _take(day, m, "b")
            out.append(_Match(d, d, "same-day", m, p, c))
    # 2. the next 30 days, earliest disposal first, earliest acquisition first
    for d in order:
        day = days[d]
        if day.sq <= _TINY:
            continue
        for a in order:
            if not d < a <= d + timedelta(days=30) or days[a].bq <= _TINY:
                continue
            m = min(day.sq, days[a].bq)
            p, c = _take(day, m, "s"), _take(days[a], m, "b")
            out.append(_Match(d, a, "30-day", m, p, c))
            if day.sq <= _TINY:
                break
    # 3. Section 104 pool, in date order
    pool_q = pool_c = ZERO
    for d in order:
        day = days[d]
        if day.bq > _TINY:
            pool_q += day.bq
            pool_c += day.bc
            day.bq = day.bc = ZERO
        if day.sq > _TINY:
            m = min(day.sq, pool_q)
            if m > _TINY:
                c = pool_c * m / pool_q
                p = _take(day, m, "s")
                pool_q -= m
                pool_c -= c
                out.append(_Match(d, None, "s104", m, p, c))
            if day.sq > _TINY:
                out.append(_Match(d, None, "unmatched", day.sq, day.sp, ZERO))
                day.sq = day.sp = ZERO
    return out, pool_q, pool_c


def uk_gains(fills: list[TaxFill], start: date, end: date, *, fx: FxRates | None = None,
             tz: str = UK_TZ) -> GainsReport:
    """HMRC share matching for disposals dated ``start``..``end`` (inclusive).

    Pass every fill you have, not just the period's: the pool needs the whole
    history and the 30-day rule looks past the period end.
    """
    fx = fx or IdentityRates()
    zone = ZoneInfo(tz)
    rep = GainsReport("uk", start, end, fx.report_currency, fx.source, tz)
    if fx.is_identity:
        rep.warnings.append(f"Amounts are in {fx.account_currency}, not sterling. HMRC needs GBP: "
                            "pass an exchange-rate file (--fx-file) or rate (--fx-rate).")
    per_symbol = _uk_days(fills, fx, zone)
    for sym in sorted(per_symbol):
        matches, _q, _c = _uk_symbol(per_symbol[sym])
        for m in matches:
            if not _in_period(m.disposed, start, end):
                continue
            note = ""
            if m.rule == "unmatched":
                note = "no acquisition to match: short sale held over 30 days, or history incomplete"
                rep.warnings.append(f"{sym} {m.disposed}: {m.qty} sold with nothing to match; "
                                    "reported at zero cost. Check this disposal by hand.")
            rep.lines.append(GainLine(sym, m.disposed, m.acquired, m.rule, m.qty,
                                      cents(m.proceeds), cents(m.cost), note=note))
    rep.lines.sort(key=lambda ln: (ln.disposed, ln.symbol, ln.rule))
    return rep


def _uk_days(fills: list[TaxFill], fx: FxRates, zone: ZoneInfo,
             until: date | None = None) -> dict[str, dict[date, _Day]]:
    per_symbol: dict[str, dict[date, _Day]] = defaultdict(lambda: defaultdict(_Day))
    for f in restate_splits(fills):
        if f.quantity <= 0:
            continue
        d = _local_date(f.timestamp, zone)
        if until is not None and d > until:
            continue
        day = per_symbol[f.symbol][d]
        gross = f.quantity * f.price
        if f.side == "buy":
            day.bq += f.quantity
            day.bc += fx.convert(gross + f.commission, d)
        else:
            day.sq += f.quantity
            day.sp += fx.convert(gross - f.commission, d)
    return per_symbol


def section104_pools(fills: list[TaxFill], as_of: date, *, fx: FxRates | None = None,
                     tz: str = UK_TZ) -> dict[str, tuple[Decimal, Decimal]]:
    """Section 104 holding (quantity, pooled cost) per symbol at the end of ``as_of``.

    Uses only fills up to ``as_of``, so a buy-back in the 30 days after it
    (which would be matched to an earlier sale instead of the pool) is not
    yet known: treat the result as provisional until 30 days later.
    """
    days = _uk_days(fills, fx or IdentityRates(), ZoneInfo(tz), until=as_of)
    out: dict[str, tuple[Decimal, Decimal]] = {}
    for sym in sorted(days):
        _, q, c = _uk_symbol(days[sym])
        if q > _TINY:
            out[sym] = (q, c)
    return out
