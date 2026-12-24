"""Tests for trade history persistence (trading_ai.storage)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from trading_ai.brokers.paper import CommissionModel, PaperBroker, SlippageModel
from trading_ai.core.events import EventBus, OrderEvent
from trading_ai.core.models import Order, OrderSide, OrderStatus
from trading_ai.storage import StoredTradeSource, TradeLedger, TradeRecorder, TradingStore

T0 = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)


@pytest.fixture
def db_url(tmp_path):
    return f"sqlite:///{tmp_path / 'history' / 'trading.db'}"


@pytest.fixture
def store(db_url):
    st = TradingStore(db_url)
    yield st
    st.dispose()


def _fill(side, qty, price, minutes=0, commission=0.0, symbol="AAPL"):
    return {"symbol": symbol, "side": side, "quantity": qty, "price": price,
            "commission": commission, "timestamp": T0 + timedelta(minutes=minutes),
            "order_id": f"o{minutes}"}


# ── Ledger ───────────────────────────────────────────────────

class TestTradeLedger:
    def test_long_round_trip(self):
        led = TradeLedger()
        assert led.apply(_fill("buy", 10, 100.0, commission=1.0)) == []
        (t,) = led.apply(_fill("sell", 10, 110.0, minutes=5, commission=1.0))
        assert t["side"] == "buy"
        assert t["gross_pnl"] == pytest.approx(100.0)
        assert t["commission"] == pytest.approx(2.0)
        assert t["net_pnl"] == pytest.approx(98.0)
        assert "AAPL" not in led.lots

    def test_short_round_trip(self):
        led = TradeLedger()
        led.apply(_fill("sell", 5, 50.0))
        (t,) = led.apply(_fill("buy", 5, 40.0, minutes=1))
        assert t["side"] == "sell"
        assert t["gross_pnl"] == pytest.approx(50.0)

    def test_average_cost_and_partial_close(self):
        led = TradeLedger()
        led.apply(_fill("buy", 10, 100.0, commission=2.0))
        led.apply(_fill("buy", 10, 110.0, minutes=1, commission=2.0))
        (t,) = led.apply(_fill("sell", 5, 120.0, minutes=2))
        assert t["entry_price"] == pytest.approx(105.0)
        assert t["gross_pnl"] == pytest.approx(75.0)
        assert t["commission"] == pytest.approx(1.0)   # 5/20 of the 4.0 entry commission
        assert led.lots["AAPL"].quantity == pytest.approx(15)
        assert led.lots["AAPL"].commission == pytest.approx(3.0)

    def test_flip_opens_opposite_lot(self):
        led = TradeLedger()
        led.apply(_fill("buy", 10, 100.0))
        (t,) = led.apply(_fill("sell", 15, 90.0, minutes=1))
        assert t["quantity"] == pytest.approx(10)
        lot = led.lots["AAPL"]
        assert lot.side == "sell" and lot.quantity == pytest.approx(5)
        assert lot.avg_price == pytest.approx(90.0)


# ── Store ────────────────────────────────────────────────────

class TestTradingStore:
    def test_creates_sqlite_file_and_parent_dir(self, db_url, tmp_path, store):
        assert (tmp_path / "history" / "trading.db").exists()
        assert store.dialect == "sqlite"

    def test_balance_history_round_trip(self, store):
        for i, eq in enumerate([100_000.0, 100_500.0, 99_800.0]):
            store.record_balance(run_id="r", book="b", broker="paper", cash=eq, equity=eq,
                                 timestamp=T0 + timedelta(hours=i))
        hist = store.balance_history(book="b")
        assert [h["equity"] for h in hist] == [100_000.0, 100_500.0, 99_800.0]
        assert hist[0]["timestamp"] == T0           # comes back timezone-aware UTC
        assert store.latest_balance("b")["equity"] == 99_800.0

    def test_replace_positions(self, store):
        row = {"symbol": "AAPL", "side": "buy", "quantity": 1.0, "avg_entry_price": 1.0}
        store.replace_positions("b", "paper", [row, {**row, "symbol": "MSFT"}])
        store.replace_positions("b", "paper", [row])
        assert [p["symbol"] for p in store.current_positions("b")] == ["AAPL"]

    def test_rejects_newer_schema(self, db_url, store):
        from sqlalchemy import update

        from trading_ai.storage import schema
        with store.engine.begin() as conn:
            conn.execute(update(schema.schema_info).values(value="999"))
        with pytest.raises(RuntimeError, match="newer"):
            TradingStore(db_url)


# ── Recorder with the real paper broker ─────────────────────

def _paper_broker() -> PaperBroker:
    b = PaperBroker(initial_capital=100_000.0,
                    commission=CommissionModel(pct_fee=0.0),
                    slippage=SlippageModel(max_bps=0.0))
    b.connect()
    return b


class TestTradeRecorder:
    def test_paper_round_trip_is_persisted(self, store):
        broker, bus = _paper_broker(), EventBus()
        rec = TradeRecorder(store, broker_name="paper", mode="paper")
        rec.start(["AAPL"], 100_000.0, bus)

        broker.set_price("AAPL", 100.0)
        bus.publish(OrderEvent(order=broker.submit_order(Order("AAPL", OrderSide.BUY, 10))))
        rec.sync(broker)
        assert store.current_positions(rec.book)[0]["quantity"] == 10

        broker.set_price("AAPL", 105.0)
        bus.publish(OrderEvent(order=broker.close_position("AAPL")))
        rec.stop(broker)

        (trade,) = store.recent_trades(book=rec.book)
        assert trade["net_pnl"] == pytest.approx(50.0)
        assert store.current_positions(rec.book) == []
        assert len(store.recent_orders(book=rec.book)) == 2
        assert len(store.balance_history(book=rec.book)) == 2
        assert store.recent_runs()[0]["stopped_at"] is not None
        (as_model,) = StoredTradeSource(store, book=rec.book).list_trades()
        assert as_model.net_pnl == pytest.approx(50.0)
        assert as_model.side == OrderSide.BUY
        assert store.trade_summary(rec.book) == {
            "trades": 1, "winners": 1, "win_rate": 1.0, "realised_pnl": pytest.approx(50.0)}

    def test_runs_started_in_the_same_instant_keep_their_order(self, store, monkeypatch):
        instant = datetime(2026, 12, 24, 21, 0, tzinfo=UTC)
        monkeypatch.setattr("trading_ai.storage.store._now", lambda: instant)
        for run_id in ("r0", "r1", "r2"):
            store.start_run(run_id, "paper", "paper", f"paper:{run_id}")
        assert [r["run_id"] for r in store.recent_runs()] == ["r2", "r1", "r0"]

    def test_replaying_same_order_does_not_duplicate_fill(self, store):
        broker = _paper_broker()
        rec = TradeRecorder(store, broker_name="paper", mode="paper")
        broker.set_price("AAPL", 100.0)
        order = broker.submit_order(Order("AAPL", OrderSide.BUY, 3))
        rec.record_order(order)
        rec.record_order(order)
        assert len(store.fills_for_book(rec.book)) == 1

    def test_partial_fills_from_async_broker(self, store):
        """Alpaca-style: order filled in steps; filled_price is the running average."""
        rec = TradeRecorder(store, broker_name="alpaca", mode="paper", book="alpaca:acct1")
        o = Order("MSFT", OrderSide.BUY, 10, status=OrderStatus.SUBMITTED)
        rec.record_order(o)
        o.filled_qty, o.filled_price, o.status = 4, 100.0, OrderStatus.PARTIAL
        rec.record_order(o)
        o.filled_qty, o.filled_price, o.status = 10, 103.0, OrderStatus.FILLED
        rec.record_order(o)
        fills = store.fills_for_book("alpaca:acct1")
        assert [f["quantity"] for f in fills] == [4, 6]
        assert fills[1]["price"] == pytest.approx(105.0)   # (103*10 - 100*4) / 6

    def test_fills_in_the_same_instant_keep_their_order(self, store):
        """Ids here sort against the order of events, so only the times can keep it."""
        rec = TradeRecorder(store, broker_name="paper", mode="paper", book="b")
        o = Order("AAPL", OrderSide.BUY, 10, order_id="z", filled_at=T0)
        for filled in (4, 10):
            o.filled_qty, o.filled_price, o.status = filled, 100.0, OrderStatus.PARTIAL
            rec.record_order(o)
        rec.record_order(Order("AAPL", OrderSide.SELL, 10, order_id="a", filled_at=T0,
                               filled_qty=10, filled_price=110.0, status=OrderStatus.FILLED))
        assert [(f["side"], f["quantity"]) for f in store.fills_for_book("b")] == [
            ("buy", 4), ("buy", 6), ("sell", 10)]

    def test_round_trip_in_one_instant_is_flat_after_restart(self, store):
        rec = TradeRecorder(store, broker_name="paper", mode="paper", book="b")
        for order_id, side, price in (("m", OrderSide.BUY, 90.0), ("z", OrderSide.SELL, 95.0),
                                      ("y", OrderSide.BUY, 100.0), ("a", OrderSide.SELL, 110.0)):
            rec.record_order(Order("AAPL", side, 10, order_id=order_id, filled_at=T0,
                                   filled_qty=10, filled_price=price, status=OrderStatus.FILLED))
        again = TradeLedger()
        profits = [t["net_pnl"] for f in store.fills_for_book("b") for t in again.apply(f)]
        assert profits == [pytest.approx(50.0), pytest.approx(100.0)]

    def test_cash_matches_stored_fills_on_huge_cheap_orders(self, store):
        broker = PaperBroker(initial_capital=1_000_000.0,
                             commission=CommissionModel(),
                             slippage=SlippageModel(max_bps=0.0))
        broker.connect()
        rec = TradeRecorder(store, broker_name="paper", mode="paper", book="b")
        for _ in range(40):
            for side, price in ((OrderSide.BUY, 0.016123454), (OrderSide.SELL, 0.016123456)):
                broker.set_price("AAPL", price)
                rec.record_order(broker.submit_order(Order("AAPL", side, 272_738)))
        cash = 1_000_000.0
        for f in store.fills_for_book("b"):
            sign = -1 if f["side"] == "buy" else 1
            cash += sign * f["quantity"] * f["price"] - f["commission"]
        assert broker.get_account().cash == pytest.approx(cash, abs=1e-4)

    def test_open_lot_survives_restart(self, db_url):
        st1 = TradingStore(db_url)
        rec1 = TradeRecorder(st1, broker_name="alpaca", mode="paper", book="alpaca:acct1")
        buy = Order("AAPL", OrderSide.BUY, 2, status=OrderStatus.FILLED,
                    filled_qty=2, filled_price=100.0, filled_at=T0)
        rec1.record_order(buy)
        st1.dispose()

        st2 = TradingStore(db_url)              # new process, same account
        rec2 = TradeRecorder(st2, broker_name="alpaca", mode="paper", book="alpaca:acct1")
        sell = Order("AAPL", OrderSide.SELL, 2, status=OrderStatus.FILLED,
                     filled_qty=2, filled_price=110.0, filled_at=T0 + timedelta(days=1))
        rec2.record_order(sell)
        (trade,) = st2.recent_trades(book="alpaca:acct1")
        assert trade["net_pnl"] == pytest.approx(20.0)
        assert trade["entry_time"] == T0
        st2.dispose()

    def test_sync_polls_pending_orders(self, store):
        class FakeBroker:
            def __init__(self, order):
                self.order = order
            def get_order_status(self, order_id):
                return self.order
            def get_account(self):
                from trading_ai.brokers.base import AccountInfo
                return AccountInfo("acct1", cash=1.0, equity=2.0, buying_power=3.0)
            def get_positions(self):
                return []

        rec = TradeRecorder(store, broker_name="alpaca", mode="paper", book="alpaca:acct1")
        o = Order("MSFT", OrderSide.BUY, 1, status=OrderStatus.SUBMITTED)
        rec.record_order(o)
        o.status, o.filled_qty, o.filled_price = OrderStatus.FILLED, 1, 50.0
        rec.sync(FakeBroker(o))
        assert store.open_orders("alpaca:acct1") == []
        assert len(store.fills_for_book("alpaca:acct1")) == 1
        assert store.latest_balance("alpaca:acct1")["equity"] == 2.0

    def test_database_errors_do_not_raise(self, store, monkeypatch):
        rec = TradeRecorder(store, broker_name="paper", mode="paper")

        def broken(*_a, **_k):
            raise RuntimeError("database is down")
        monkeypatch.setattr(store.engine, "begin", broken)   # simulate a broken DB
        rec.record_order(Order("AAPL", OrderSide.BUY, 1))   # must not raise
