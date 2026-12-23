"""A stock split must not look like a loss, and must not set off stop-losses."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pandas as pd
import pytest

from trading_ai.brokers.paper import CommissionModel, PaperBroker, SlippageModel
from trading_ai.core.models import Order, OrderSide
from trading_ai.engine.exits import ExitManager
from trading_ai.governance.ledger import Fill, replay
from trading_ai.portfolio.splits import SplitAdjuster
from trading_ai.reporting.lots import TaxFill, fifo_gains, uk_gains
from trading_ai.storage import TradeRecorder, TradingStore, restore_paper_account

NOW = datetime.now(UTC).replace(hour=18)
TODAY = NOW.date()


def feed(ratio: float = 4.0, ex: date = TODAY) -> Any:
    return lambda _sym: pd.Series([ratio], index=pd.DatetimeIndex([pd.Timestamp(ex, tz="UTC")]))


def broker() -> PaperBroker:
    b = PaperBroker(10_000, commission=CommissionModel(pct_fee=0), slippage=SlippageModel(0))
    b.connect()
    return b


def held(tmp_path: Any) -> tuple[PaperBroker, TradeRecorder, ExitManager, TradingStore]:
    """10 AAPL bought yesterday at 400, stop 360."""
    store = TradingStore(f"sqlite:///{tmp_path}/t.db")
    rec = TradeRecorder(store, broker_name="paper", mode="paper", book="paper:x")
    rec.start(["AAPL"], 10_000)
    b = broker()
    b.set_price("AAPL", 400.0)
    order = b.submit_order(Order(symbol="AAPL", side=OrderSide.BUY, quantity=10))
    order.filled_at = NOW - timedelta(days=1)
    rec.record_order(order)
    b.get_position("AAPL").opened_at = order.filled_at   # type: ignore[union-attr]
    exits = ExitManager()
    exits.set_levels("AAPL", OrderSide.BUY, 400.0, 360.0, 480.0)
    rec.snapshot(b)
    return b, rec, exits, store


def test_split_keeps_value_stops_and_records_in_step(tmp_path: Any) -> None:
    b, rec, exits, store = held(tmp_path)
    equity = b.get_account().equity
    adjuster = SplitAdjuster(b, exits, rec, feed())
    adjuster(NOW)
    adjuster(NOW)
    SplitAdjuster(b, exits, rec, feed())(NOW)              # as after a restart

    position = b.get_position("AAPL")
    assert position is not None and position.quantity == pytest.approx(40)
    assert position.avg_entry_price == pytest.approx(100)
    assert b.get_account().equity == pytest.approx(equity)
    levels = exits.levels("AAPL")
    assert levels is not None and (levels.stop_loss, levels.take_profit) == (90.0, 120.0)
    assert exits.check(b.get_positions(), b.get_latest_price, lambda *_: None) == []
    assert rec.expected_positions() == pytest.approx({"AAPL": 40})

    again = TradeRecorder(store, broker_name="paper", mode="paper", book="paper:x")
    assert again.expected_positions() == pytest.approx({"AAPL": 40})
    restored = broker()
    assert restore_paper_account(store, "paper:x", restored)
    assert restored.get_position("AAPL").quantity == pytest.approx(40)  # type: ignore[union-attr]


def test_shares_bought_after_the_split_are_left_alone(tmp_path: Any) -> None:
    b, rec, exits, _ = held(tmp_path)
    SplitAdjuster(b, exits, rec, feed(ex=TODAY - timedelta(days=5)))(NOW)
    assert b.get_position("AAPL").quantity == pytest.approx(10)  # type: ignore[union-attr]


def test_real_broker_is_adjusted_only_once_it_shows_the_new_count(tmp_path: Any) -> None:
    b, rec, exits, _ = held(tmp_path)

    class Real:                        # no apply_split: the broker does it itself
        def get_position(self, sym: str) -> Any:
            return b.get_position(sym)

        def get_positions(self) -> Any:
            return b.get_positions()

        def get_account(self) -> Any:
            return b.get_account()

    alerts: list[bool] = []
    adjuster = SplitAdjuster(Real(), exits, rec, feed(),
                             alert=lambda _m, _s, urgent: alerts.append(urgent))
    adjuster(NOW)
    assert rec.expected_positions() == pytest.approx({"AAPL": 10})
    assert exits.levels("AAPL").stop_loss == 360.0  # type: ignore[union-attr]
    b.set_price("AAPL", 100.0)         # already trading split, count not updated
    sold: list[str] = []
    assert exits.check(b.get_positions(), b.get_latest_price,
                       lambda s, _r: sold.append(s)) == [] and sold == []
    assert alerts == [True]
    b.apply_split("AAPL", 4.0)
    adjuster(NOW + timedelta(minutes=11))
    assert rec.expected_positions() == pytest.approx({"AAPL": 40})
    assert exits.levels("AAPL").stop_loss == 90.0  # type: ignore[union-attr]
    assert not exits.on_hold("AAPL") and alerts == [True, False]


def test_split_listed_later_on_the_day_is_still_picked_up(tmp_path: Any) -> None:
    b, rec, exits, _ = held(tmp_path)
    listed: list[bool] = []

    def late(sym: str) -> pd.Series:
        return feed()(sym) if listed else pd.Series(dtype=float)

    after_midnight = datetime(NOW.year, NOW.month, NOW.day, 5, 30, tzinfo=UTC)   # 00:30 New York
    adjuster = SplitAdjuster(b, exits, rec, late)
    adjuster(after_midnight)
    listed.append(True)
    adjuster(after_midnight + timedelta(minutes=6))
    assert b.get_position("AAPL").quantity == pytest.approx(40)  # type: ignore[union-attr]


def test_tax_reports_and_strategy_ledger_see_no_gain_from_a_split() -> None:
    def fill(side: str, qty: str, price: str, day: int, split: bool = False) -> TaxFill:
        return TaxFill("AAPL", side, Decimal(qty), Decimal(price), Decimal(0),
                       datetime(2026, 3, day, 15, tzinfo=UTC), f"f{day}", split)

    fills = [fill("buy", "10", "400", 2), fill("buy", "30", "0", 9, split=True),
             fill("sell", "40", "100", 20)]
    for report in (fifo_gains(fills, date(2026, 1, 1), date(2026, 12, 31)),
                   uk_gains(fills, date(2026, 1, 1), date(2026, 12, 31))):
        assert report.totals()["net"] == 0
        assert not [ln for ln in report.lines if ln.rule == "unmatched"]

    at = datetime(2026, 3, 2, tzinfo=UTC)
    book = replay([Fill(at, "s", "AAPL", "buy", Decimal(10), Decimal(400), Decimal(0)),
                   Fill(at, "-", "AAPL", "buy", Decimal(30), Decimal(0), Decimal(0), split=True)])
    position = book.positions[("s", "AAPL")]
    assert (position.qty, position.avg) == (Decimal(40), Decimal(100))
    assert sum(book.unrealised().values()) == 0


def test_broker_restating_before_the_feed_lists_the_split_holds_the_stop(tmp_path: Any) -> None:
    b, rec, exits, _ = held(tmp_path)
    listed: list[bool] = []
    alerts: list[bool] = []

    class Real:
        def get_position(self, sym: str) -> Any:
            return b.get_position(sym)

        def get_positions(self) -> Any:
            return b.get_positions()

        def get_account(self) -> Any:
            return b.get_account()

    def late(sym: str) -> pd.Series:
        return feed()(sym) if listed else pd.Series(dtype=float)

    adjuster = SplitAdjuster(Real(), exits, rec, late,
                             alert=lambda _m, _s, urgent: alerts.append(urgent))
    adjuster(NOW)
    assert not exits.on_hold("AAPL")
    b.apply_split("AAPL", 4.0)                 # the broker knows first
    b.set_price("AAPL", 100.0)
    adjuster(NOW + timedelta(minutes=1))
    adjuster(NOW + timedelta(minutes=2))
    assert exits.check(b.get_positions(), b.get_latest_price, lambda *_: None) == []
    assert exits.on_hold("AAPL") and alerts == [True]

    listed.append(True)                        # the feed catches up
    adjuster(NOW + timedelta(minutes=6))
    assert not exits.on_hold("AAPL")
    assert exits.levels("AAPL").stop_loss == 90.0  # type: ignore[union-attr]


def test_buying_more_is_not_mistaken_for_a_split(tmp_path: Any) -> None:
    b, rec, exits, _ = held(tmp_path)

    class Real:
        def get_position(self, sym: str) -> Any:
            return b.get_position(sym)

        def get_positions(self) -> Any:
            return b.get_positions()

    b.submit_order(Order(symbol="AAPL", side=OrderSide.BUY, quantity=10))  # not yet recorded
    SplitAdjuster(Real(), exits, rec, lambda _s: pd.Series(dtype=float))(NOW)
    assert not exits.on_hold("AAPL")


def test_an_unlisted_split_asks_the_feed_every_five_minutes_not_every_pass(tmp_path: Any) -> None:
    b, rec, exits, _ = held(tmp_path)
    asked: list[str] = []

    class Real:
        def get_position(self, sym: str) -> Any:
            return b.get_position(sym)

        def get_positions(self) -> Any:
            return b.get_positions()

    def never(sym: str) -> pd.Series:
        asked.append(sym)
        return pd.Series(dtype=float)

    b.apply_split("AAPL", 4.0)
    adjuster = SplitAdjuster(Real(), exits, rec, never)
    for minute in range(11):
        adjuster(NOW + timedelta(minutes=minute))
    assert len(asked) == 3 and exits.on_hold("AAPL")


@pytest.mark.parametrize(("sold", "ratio"), [(40, 4.0), (10, 4.0), (5, 0.5)])
def test_selling_restated_shares_before_the_split_is_listed(
        tmp_path: Any, sold: float, ratio: float) -> None:
    """A kill between the broker's split and the feed's must not leave a phantom short."""
    b, rec, exits, store = held(tmp_path)
    listed: list[bool] = []

    class Real:
        def get_position(self, sym: str) -> Any:
            return b.get_position(sym)

        def get_positions(self) -> Any:
            return b.get_positions()

        def get_account(self) -> Any:
            return b.get_account()

    def late(sym: str) -> pd.Series:
        return feed(ratio)(sym) if listed else pd.Series(dtype=float)

    adjuster = SplitAdjuster(Real(), exits, rec, late)
    b.apply_split("AAPL", ratio)
    price = 400.0 / ratio
    b.set_price("AAPL", price)
    adjuster(NOW)
    sale = b.submit_order(Order(symbol="AAPL", side=OrderSide.SELL, quantity=sold))
    adjuster(NOW + timedelta(seconds=1))       # sale done at the broker, not yet recorded
    rec.record_order(sale)

    left = 10 * ratio - sold
    assert rec.expected_positions() == ({"AAPL": left} if left else {})
    [trade] = store.recent_trades(limit=10, book="paper:x")
    assert float(trade["net_pnl"]) == pytest.approx(0.0, abs=1e-6)
    again = TradeRecorder(store, broker_name="paper", mode="paper", book="paper:x")
    assert again.expected_positions() == rec.expected_positions()

    adjuster(NOW + timedelta(minutes=2))
    assert exits.on_hold("AAPL") == bool(left)     # the stop left is in old prices
    listed.append(True)
    adjuster(NOW + timedelta(minutes=8))
    adjuster(NOW + timedelta(minutes=70))
    assert not exits.on_hold("AAPL")
    assert rec.expected_positions() == again.expected_positions()
    if left:
        assert exits.levels("AAPL").stop_loss == pytest.approx(360.0 / ratio)  # type: ignore[union-attr]


def test_a_new_position_after_an_early_sale_is_not_held(tmp_path: Any) -> None:
    b, rec, exits, _ = held(tmp_path)
    listed: list[bool] = []

    class Real:
        def get_position(self, sym: str) -> Any:
            return b.get_position(sym)

        def get_positions(self) -> Any:
            return b.get_positions()

        def get_account(self) -> Any:
            return b.get_account()

    def late(sym: str) -> pd.Series:
        return feed()(sym) if listed else pd.Series(dtype=float)

    adjuster = SplitAdjuster(Real(), exits, rec, late)
    b.apply_split("AAPL", 4.0)
    b.set_price("AAPL", 100.0)
    adjuster(NOW)
    rec.record_order(b.submit_order(Order(symbol="AAPL", side=OrderSide.SELL, quantity=40)))
    rec.record_order(b.submit_order(Order(symbol="AAPL", side=OrderSide.BUY, quantity=8)))
    exits.set_levels("AAPL", OrderSide.BUY, 100.0, 90.0, 120.0)

    adjuster(NOW + timedelta(minutes=6))
    assert not exits.on_hold("AAPL")
    listed.append(True)
    adjuster(NOW + timedelta(minutes=80))
    assert not exits.on_hold("AAPL")
    assert exits.levels("AAPL").stop_loss == 90.0  # type: ignore[union-attr]
    assert rec.expected_positions() == {"AAPL": 8}
