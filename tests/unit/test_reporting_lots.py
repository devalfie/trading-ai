"""Realised gains by lot: FIFO (generic/US) and HMRC share matching (UK)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from trading_ai.reporting import periods
from trading_ai.reporting.fx import ConstantRate, FxError, TableRates
from trading_ai.reporting.lots import TaxFill, fifo_gains, section104_pools, uk_gains

GBP = ConstantRate(D(1), report_currency="GBP")   # amounts already in pounds


def f(day: str, side: str, qty, price, comm=0, sym="WS", hour=12) -> TaxFill:
    ts = datetime.fromisoformat(day).replace(hour=hour, tzinfo=UTC)
    return TaxFill(sym, side, D(str(qty)), D(str(price)), D(str(comm)), ts, f"{day}-{side}-{qty}")


def lines_by_rule(rep):
    return {ln.rule: ln for ln in rep.lines}


# ── HMRC worked examples ─────────────────────────────────────

class TestHmrcExamples:
    def test_hs284_example_3_section_104_pool(self):
        """HS284 Example 3 (2023): HMRC rounds pool costs to whole pounds; we keep pence."""
        fills = [
            f("2014-04-10", "buy", 1000, "4.00", 150),
            f("2017-09-10", "buy", 500, "4.10", 80),
            f("2022-05-10", "sell", 700, "4.80", 100),
            f("2023-02-10", "sell", 400, "5.20", 105),
        ]
        y1 = uk_gains(fills, date(2022, 4, 6), date(2023, 4, 5), fx=GBP)
        first, second = y1.lines
        # HMRC: proceeds 3,360 - 100 costs; pool cost 2,931 (6,280 x 700/1,500); gain 329.
        assert first.rule == second.rule == "s104"
        assert first.proceeds == D("3260.00") and first.cost == D("2930.67")
        assert abs(first.gain - D(329)) < 1
        # HMRC: 2,080 - 105; pool cost 1,675 of 3,349 carried; gain 300.
        assert second.proceeds == D("1975.00") and second.cost == D("1674.67")
        assert abs(second.gain - D(300)) < 1
        pool = section104_pools(fills, date(2023, 4, 5), fx=GBP)
        q, c = pool["WS"]
        assert q == 400 and abs(c - D(1674)) < 1       # HMRC carries 400 shares, £1,674

    def test_hs284_example_2_bed_and_breakfast(self):
        """HS284 Example 2: 4,000 sold 30 Aug 2025 for £6,000; 500 rebought 11 Sep for £850."""
        fills = [
            f("2020-01-10", "buy", 9500, "1.00"),
            f("2025-08-30", "sell", 4000, "1.50"),
            f("2025-09-11", "buy", 500, "1.70"),
        ]
        rep = uk_gains(fills, date(2025, 4, 6), date(2026, 4, 5), fx=GBP)
        by = lines_by_rule(rep)
        bnb = by["30-day"]
        assert bnb.quantity == 500 and bnb.acquired == date(2025, 9, 11)
        assert (bnb.proceeds, bnb.cost, bnb.gain) == (D("750.00"), D("850.00"), D("-100.00"))
        assert by["s104"].quantity == 3500
        assert rep.totals()["disposals"] == 1


# ── UK rules ─────────────────────────────────────────────────

class TestUkMatching:
    def test_same_day_then_30_day_then_pool(self):
        fills = [
            f("2026-05-01", "buy", 100, 10),
            f("2026-07-01", "sell", 100, 12),
            f("2026-07-01", "buy", 20, "11.5", hour=15),
            f("2026-07-15", "buy", 50, 9),
            f("2026-09-01", "sell", 70, 10),
        ]
        rep = uk_gains(fills, date(2026, 4, 6), date(2027, 4, 5), fx=GBP)
        july = [ln for ln in rep.lines if ln.disposed == date(2026, 7, 1)]
        got = {ln.rule: (ln.quantity, ln.proceeds, ln.cost) for ln in july}
        assert got == {"same-day": (20, D("240.00"), D("230.00")),
                       "30-day": (50, D("600.00"), D("450.00")),
                       "s104": (30, D("360.00"), D("300.00"))}
        (sept,) = [ln for ln in rep.lines if ln.disposed == date(2026, 9, 1)]
        assert sept.rule == "s104" and sept.cost == D("700.00")   # the 15 Jul buy never joined the pool
        t = rep.totals()
        assert t["disposals"] == 2 and t["net"] == D("220.00") and t["losses"] == 0

    def test_later_buy_matches_its_own_same_day_sale_first(self):
        fills = [
            f("2026-05-01", "buy", 100, 10),
            f("2026-06-01", "sell", 50, 12),
            f("2026-06-10", "buy", 30, 11),
            f("2026-06-10", "sell", 30, 13),   # takes the 10 Jun buy first (same day)
        ]
        rep = uk_gains(fills, date(2026, 4, 6), date(2027, 4, 5), fx=GBP)
        june1 = {ln.rule for ln in rep.lines if ln.disposed == date(2026, 6, 1)}
        assert june1 == {"s104"}

    def test_earlier_disposal_has_priority_for_30_day_buys(self):
        fills = [
            f("2026-05-01", "buy", 100, 10),
            f("2026-06-01", "sell", 40, 12),
            f("2026-06-05", "sell", 40, 12),
            f("2026-06-20", "buy", 50, 11),
        ]
        rep = uk_gains(fills, date(2026, 4, 6), date(2027, 4, 5), fx=GBP)
        bnb = [(ln.disposed, ln.quantity) for ln in rep.lines if ln.rule == "30-day"]
        assert bnb == [(date(2026, 6, 1), 40), (date(2026, 6, 5), 10)]

    def test_buy_31_days_later_goes_to_the_pool(self):
        fills = [f("2026-05-01", "buy", 10, 10), f("2026-06-01", "sell", 10, 8),
                 f("2026-07-02", "buy", 10, 7)]
        rep = uk_gains(fills, date(2026, 4, 6), date(2027, 4, 5), fx=GBP)
        assert [ln.rule for ln in rep.lines] == ["s104"]

    def test_30_day_rule_looks_past_tax_year_end(self):
        fills = [f("2026-01-01", "buy", 10, 10), f("2027-04-01", "sell", 10, 12),
                 f("2027-04-20", "buy", 10, 11)]
        rep = uk_gains(fills, date(2026, 4, 6), date(2027, 4, 5), fx=GBP)
        assert [(ln.rule, ln.acquired) for ln in rep.lines] == [("30-day", date(2027, 4, 20))]

    def test_disposal_dates_use_uk_time(self):
        # 23:30 UTC on 5 April 2027 is 00:30 BST on 6 April: next tax year.
        fills = [f("2026-05-01", "buy", 10, 10),
                 TaxFill("WS", "sell", D(10), D(12), D(0),
                         datetime(2027, 4, 5, 23, 30, tzinfo=UTC), "late")]
        this_year = uk_gains(fills, *_bounds(periods.uk_tax_year("2026-27")), fx=GBP)
        next_year = uk_gains(fills, *_bounds(periods.uk_tax_year("2027-28")), fx=GBP)
        assert this_year.lines == [] and len(next_year.lines) == 1

    def test_unmatched_short_sale_is_flagged(self):
        rep = uk_gains([f("2026-05-01", "sell", 5, 10)], date(2026, 4, 6), date(2027, 4, 5), fx=GBP)
        (ln,) = rep.lines
        assert ln.rule == "unmatched" and ln.cost == 0
        assert any("nothing to match" in w for w in rep.warnings)

    def test_usd_amounts_converted_at_each_date(self, tmp_path: Path):
        rates = tmp_path / "rates.csv"
        rates.write_text("date,usd_per_gbp\n2026-05-01,1.25\n2026-09-01,1.30\n")
        fx = TableRates.from_csv(rates)
        fills = [f("2026-05-01", "buy", 10, 100, 5), f("2026-09-02", "sell", 10, 130, 0)]
        (ln,) = uk_gains(fills, date(2026, 4, 6), date(2027, 4, 5), fx=fx).lines
        assert ln.cost == D("804.00")          # (1000 + 5) / 1.25
        assert ln.proceeds == D("1000.00")     # 1300 / 1.30
        rep = uk_gains(fills, date(2026, 4, 6), date(2027, 4, 5))
        assert rep.currency == "USD" and any("not sterling" in w for w in rep.warnings)

    def test_rate_missing_for_early_date_is_an_error(self, tmp_path: Path):
        rates = tmp_path / "r.csv"
        rates.write_text("2026-06-01,1.3\n")
        with pytest.raises(FxError):
            uk_gains([f("2026-05-01", "buy", 1, 1)], date(2026, 4, 6), date(2027, 4, 5),
                     fx=TableRates.from_csv(rates))


def _bounds(p):
    return p.first_day, p.last_day


# ── FIFO ─────────────────────────────────────────────────────

class TestFifo:
    def test_fifo_order_and_terms(self):
        fills = [f("2025-01-02", "buy", 10, 100, 1), f("2026-03-01", "buy", 10, 120, 1),
                 f("2026-06-01", "sell", 15, 130, 3)]
        rep = fifo_gains(fills, date(2026, 1, 1), date(2026, 12, 31))
        first, second = rep.lines
        assert (first.quantity, first.acquired, first.term) == (10, date(2025, 1, 2), "long")
        assert first.cost == D("1001.00") and first.proceeds == D("1298.00")
        assert (second.quantity, second.term) == (5, "short")
        assert second.cost == D("600.50") and second.proceeds == D("649.00")
        t = rep.totals()
        assert t["net_long_term"] == D("297.00") and t["net_short_term"] == D("48.50")

    def test_short_sale_round_trip(self):
        rep = fifo_gains([f("2026-02-01", "sell", 5, 50), f("2026-02-10", "buy", 5, 40)],
                         date(2026, 1, 1), date(2026, 12, 31))
        (ln,) = rep.lines
        assert ln.gain == D("50.00") and ln.note == "short sale" and ln.disposed == date(2026, 2, 10)

    def test_wash_sale_flag_only(self):
        fills = [f("2026-01-05", "buy", 10, 100), f("2026-02-01", "sell", 10, 90),
                 f("2026-02-15", "buy", 10, 92)]
        (ln,) = fifo_gains(fills, date(2026, 1, 1), date(2026, 12, 31)).lines
        assert ln.wash_sale and ln.gain == D("-100.00")   # flagged, not adjusted

    def test_no_wash_flag_without_rebuy(self):
        fills = [f("2026-01-05", "buy", 10, 100), f("2026-03-01", "sell", 10, 90)]
        (ln,) = fifo_gains(fills, date(2026, 1, 1), date(2026, 12, 31)).lines
        assert not ln.wash_sale


class TestPeriods:
    def test_uk_tax_year(self):
        p = periods.uk_tax_year("2026/27")
        assert (p.first_day, p.last_day) == (date(2026, 4, 6), date(2027, 4, 5))
        assert p.start == datetime(2026, 4, 5, 23, 0, tzinfo=UTC)     # BST midnight
        with pytest.raises(ValueError):
            periods.uk_tax_year("2026-28")

    def test_month(self):
        p = periods.month("2028-02")
        assert p.last_day == date(2028, 2, 29)
        with pytest.raises(ValueError):
            periods.month("2026-13")

    def test_tax_year_of(self):
        assert periods.uk_tax_year_of(date(2027, 4, 5)).label == "2026-27"
        assert periods.uk_tax_year_of(date(2027, 4, 6)).label == "2027-28"


# ── properties ───────────────────────────────────────────────

_trades = st.lists(st.tuples(st.integers(0, 120), st.integers(1, 50), st.integers(50, 150)),
                   min_size=1, max_size=25)


def _long_only(raw):
    """Buy/sell sequence that never sells more than it holds, ending flat."""
    fills, held, base = [], 0, datetime(2026, 5, 1, 12, tzinfo=UTC)
    for i, (day, qty, price) in enumerate(sorted(raw)):
        at = base + timedelta(days=day, minutes=i)
        if i % 2 == 0 or held == 0:
            fills.append(TaxFill("X", "buy", D(qty), D(price), D(1), at, f"b{i}"))
            held += qty
        else:
            q = min(qty, held)
            fills.append(TaxFill("X", "sell", D(q), D(price), D(1), at, f"s{i}"))
            held -= q
    if held:
        fills.append(TaxFill("X", "sell", D(held), D(100), D(1), base + timedelta(days=200), "last"))
    return fills


@settings(max_examples=60, deadline=None)
@given(_trades)
def test_closed_out_totals_match_cash_flow(raw):
    """Once flat, total gain under either rule equals cash in minus cash out (to rounding)."""
    fills = _long_only(raw)
    cash = sum(((f.quantity * f.price - f.commission) if f.side == "sell"
                else -(f.quantity * f.price + f.commission)) for f in fills)
    n = len(fills)
    for rep in (fifo_gains(fills, date(2026, 1, 1), date(2027, 12, 31)),
                uk_gains(fills, date(2026, 1, 1), date(2027, 12, 31), fx=GBP)):
        sold = sum(f.quantity for f in fills if f.side == "sell")
        assert sum(ln.quantity for ln in rep.lines) == sold
        assert abs(rep.totals()["net"] - cash) <= D("0.01") * n
        assert not rep.warnings
