"""P&L attribution by strategy, symbol and long/short; sums reconcile to the cent."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from hypothesis import given, settings
from hypothesis import strategies as st

from trading_ai.governance.attribution import attribute
from trading_ai.governance.ledger import Fill

T0 = datetime(2026, 11, 2, 15, 0, tzinfo=UTC)


def f(i: int, sid: str, sym: str, side: str, qty: str, px: str, comm: str = "0") -> Fill:
    return Fill(T0 + timedelta(minutes=i), sid, sym, side, Decimal(qty), Decimal(px), Decimal(comm))


def by(report: dict, key: str, field: str = "net_pnl") -> dict:
    name = {"by_strategy": "strategy_id", "by_symbol": "symbol", "by_direction": "direction"}[key]
    return {r[name]: r[field] for r in report[key]}


def test_long_short_and_costs_split() -> None:
    fills = [
        f(0, "trend", "SPY", "buy", "10", "100", "1"),
        f(1, "trend", "SPY", "sell", "10", "110", "1"),     # long +100, costs 2
        f(2, "revert", "QQQ", "sell", "5", "200", "1"),     # short
        f(3, "revert", "QQQ", "buy", "5", "190", "1"),      # short +50, costs 2
    ]
    rep = attribute(fills)
    assert by(rep, "by_strategy") == {"revert": 48.0, "trend": 98.0}
    assert by(rep, "by_strategy", "commission") == {"revert": 2.0, "trend": 2.0}
    assert by(rep, "by_strategy", "gross_pnl") == {"revert": 50.0, "trend": 100.0}
    assert by(rep, "by_direction") == {"long": 98.0, "short": 48.0}
    assert rep["total_net_pnl"] == 146.0 and rep["reconciles"]


def test_open_positions_marked_and_flip_through_zero() -> None:
    fills = [
        f(0, "a", "SPY", "buy", "10", "100"),
        f(1, "a", "SPY", "sell", "15", "105"),       # closes long (+50), opens 5 short at 105
    ]
    rep = attribute(fills, marks={"SPY": Decimal("100")})
    assert by(rep, "by_direction") == {"long": 50.0, "short": 25.0}
    assert rep["total_net_pnl"] == 75.0


def test_since_reports_only_the_window() -> None:
    fills = [
        f(0, "a", "SPY", "buy", "10", "100"),
        f(10, "a", "SPY", "sell", "10", "103", "1"),
    ]
    since = T0 + timedelta(minutes=5)
    # Before the window the position was worth +0 at the last price (100); the window earned 30 - 1.
    assert attribute(fills, since=since)["total_net_pnl"] == 29.0
    assert attribute(fills)["total_net_pnl"] == 29.0


def test_unattributed_fills_still_count() -> None:
    rep = attribute([f(0, "unattributed", "SPY", "buy", "1", "10"), f(1, "unattributed", "SPY", "sell", "1", "12")])
    assert by(rep, "by_strategy") == {"unattributed": 2.0}


_fill = st.tuples(
    st.sampled_from(["a", "b", "c"]), st.sampled_from(["SPY", "QQQ", "BTC/USD"]),
    st.sampled_from(["buy", "sell"]),
    st.decimals(min_value="0.001", max_value="500", places=3),
    st.decimals(min_value="1", max_value="1000", places=2),
    st.decimals(min_value="0", max_value="5", places=2),
)


@settings(max_examples=150, deadline=None)
@given(st.lists(_fill, min_size=1, max_size=60), st.integers(min_value=0, max_value=60))
def test_every_breakdown_sums_to_the_total_within_a_cent(raw: list, cut: int) -> None:
    fills = [f(i, r[0], r[1], r[2], str(r[3]), str(r[4]), str(r[5])) for i, r in enumerate(raw)]
    since = T0 + timedelta(minutes=cut) if cut else None
    rep = attribute(fills, since=since)
    assert rep["reconciles"]
    total = Decimal(str(rep["total_net_pnl"]))
    rounding = Decimal("0.005") * max(1, len(rep["by_strategy"]))
    assert abs(sum(Decimal(str(v)) for v in by(rep, "by_strategy").values()) - total) <= Decimal("0.01") + rounding


def test_closed_book_matches_cash_flow_identity() -> None:
    """With everything flat, total net P&L = sells - buys - commissions, exactly."""
    fills = [
        f(0, "a", "SPY", "buy", "3", "101.37", "0.35"),
        f(1, "b", "SPY", "buy", "2", "99.10", "0.35"),
        f(2, "a", "SPY", "sell", "3", "98.21", "0.35"),
        f(3, "b", "SPY", "sell", "2", "104.99", "0.35"),
    ]
    cash = sum((x.price * x.quantity * (1 if x.side == "sell" else -1) - x.commission for x in fills), Decimal(0))
    assert Decimal(str(attribute(fills)["total_net_pnl"])) == cash.quantize(Decimal("0.01"))
