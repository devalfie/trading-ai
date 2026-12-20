"""Order idempotency, broker reconciliation and persistent paper accounts."""

from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
import pytest

from trading_ai.brokers.alpaca import AlpacaBroker
from trading_ai.brokers.paper import PaperBroker
from trading_ai.core.events import EventBus, OrderEvent
from trading_ai.core.ids import CLIENT_ID_PREFIX
from trading_ai.core.models import Order, OrderSide, OrderStatus, Position
from trading_ai.engine.reconciliation import Reconciler, diff_positions, signed_positions
from trading_ai.storage import TradeRecorder, TradingStore, restore_paper_account


@pytest.fixture
def store(tmp_path):
    st = TradingStore(f"sqlite:///{tmp_path / 'trading.db'}")
    yield st
    st.dispose()


def _paper() -> PaperBroker:
    b = PaperBroker(initial_capital=100_000.0)
    b.connect()
    b.set_price("AAPL", 100.0)
    b.set_price("MSFT", 200.0)
    return b


# ── pure helpers ────────────────────────────────────────────

def test_signed_positions_and_diff() -> None:
    pos = [Position("AAPL", OrderSide.BUY, 10, 100.0), Position("TSLA", OrderSide.SELL, 3, 50.0)]
    assert signed_positions(pos) == {"AAPL": 10, "TSLA": -3}
    diffs = diff_positions({"AAPL": 10, "MSFT": 5}, {"AAPL": 10, "TSLA": -3})
    assert [(d.symbol, d.expected, d.actual) for d in diffs] == [("MSFT", 5, 0), ("TSLA", 0, -3)]


# ── reconciler ──────────────────────────────────────────────

def test_startup_baseline_then_new_mismatch_pauses_after_two_checks() -> None:
    broker = _paper()
    broker.submit_order(Order("AAPL", OrderSide.BUY, 10))   # opened "before" our records
    expected: dict[str, float] = {}
    paused: list[str] = []
    rec = Reconciler(broker, expected=lambda: dict(expected), on_mismatch=paused.append)

    start = rec.startup()
    assert not start.ok and start.diffs[0].symbol == "AAPL"
    assert rec.check().ok                                    # baseline accepted

    broker.submit_order(Order("MSFT", OrderSide.BUY, 2))     # untracked fill
    assert not rec.check().ok and paused == []               # first strike: maybe in flight
    rec.check()
    assert len(paused) == 1 and "MSFT" in paused[0]
    rec.check()
    assert len(paused) == 1                                  # alert once, not every cycle

    rec.accept_current()
    assert rec.check().ok


def test_transient_mismatch_does_not_pause() -> None:
    broker = _paper()
    expected: dict[str, float] = {}
    paused: list[str] = []
    rec = Reconciler(broker, expected=lambda: dict(expected), on_mismatch=paused.append)
    rec.startup()
    broker.submit_order(Order("AAPL", OrderSide.BUY, 1))
    rec.check()                                              # fill not recorded yet
    expected["AAPL"] = 1                                     # recorder caught up
    assert rec.check().ok and paused == []


def test_broker_outage_is_not_a_mismatch() -> None:
    broker = _paper()
    paused: list[str] = []
    rec = Reconciler(broker, expected=dict, on_mismatch=paused.append, confirm_cycles=1)
    rec.startup()
    broker.disconnect()
    broker.get_positions = lambda: (_ for _ in ()).throw(ConnectionError("down"))  # type: ignore[method-assign]
    report = rec.check()
    assert report.error and paused == []
    assert rec.state()["ok"] is False


def test_startup_adopts_unknown_open_orders(store) -> None:
    broker = _paper()
    rec_db = TradeRecorder(store, broker_name="paper", mode="paper", book="paper:test")
    stray = Order("AAPL", OrderSide.BUY, 1, status=OrderStatus.SUBMITTED)
    broker.get_open_orders = lambda symbol=None: [stray]     # type: ignore[method-assign]
    r = Reconciler(broker, expected=rec_db.expected_positions,
                   adopt_order=rec_db.record_order, known_order=rec_db.knows_order)
    assert r.startup().adopted_orders == 1
    assert rec_db.knows_order(stray.order_id)
    assert r.startup().adopted_orders == 0                   # not adopted twice


def test_recorder_expected_positions_match_paper_broker(store) -> None:
    broker, bus = _paper(), EventBus()
    rec = TradeRecorder(store, broker_name="paper", mode="paper", book="paper:x")
    rec.start(["AAPL"], 100_000.0, bus)
    bus.publish(OrderEvent(order=broker.submit_order(Order("AAPL", OrderSide.BUY, 10))))
    bus.publish(OrderEvent(order=broker.submit_order(Order("AAPL", OrderSide.SELL, 4))))
    assert rec.expected_positions() == pytest.approx({"AAPL": 6})
    r = Reconciler(broker, expected=rec.expected_positions)
    assert r.startup().ok


def test_recorder_keeps_signal_id_when_broker_reread(store) -> None:
    rec = TradeRecorder(store, broker_name="alpaca", mode="paper", book="alpaca:1")
    o = Order("AAPL", OrderSide.BUY, 1, signal_id="sig-1", notes="why",
              status=OrderStatus.SUBMITTED)
    rec.record_order(o)
    reread = Order("AAPL", OrderSide.BUY, 1, order_id=o.order_id, status=OrderStatus.FILLED,
                   filled_qty=1, filled_price=100.0)
    rec.record_order(reread)
    row = store.get_order(o.order_id)
    assert row["signal_id"] == "sig-1" and row["notes"] == "why"


# ── persistent paper account ────────────────────────────────

def test_paper_book_survives_restart(store) -> None:
    book = "paper:main"
    b1, bus = _paper(), EventBus()
    r1 = TradeRecorder(store, broker_name="paper", mode="paper", book=book)
    r1.start(["AAPL"], 100_000.0, bus)
    bus.publish(OrderEvent(order=b1.submit_order(Order("AAPL", OrderSide.BUY, 10))))
    r1.stop(b1)
    cash_before = b1.get_account().cash

    b2 = PaperBroker(initial_capital=100_000.0)
    b2.connect()
    assert restore_paper_account(store, book, b2)
    assert b2.get_account().cash == pytest.approx(cash_before)
    (pos,) = b2.get_positions()
    assert pos.symbol == "AAPL" and pos.quantity == 10

    r2 = TradeRecorder(store, broker_name="paper", mode="paper", book=book)
    assert Reconciler(b2, expected=r2.expected_positions).startup().ok
    b2.set_price("AAPL", 110.0)
    order = b2.close_position("AAPL")
    r2.record_order(order)
    (trade,) = store.recent_trades(book=book)
    assert trade["gross_pnl"] == pytest.approx(100.0, rel=0.05)


def test_restore_new_book_returns_false(store) -> None:
    assert not restore_paper_account(store, "paper:none", _paper())


# ── idempotent order ids ────────────────────────────────────

class _FakeAlpacaApi:
    def __init__(self, fail_after_accept: bool) -> None:
        self.fail = fail_after_accept
        self.by_client: dict[str, SimpleNamespace] = {}
        self.calls = 0

    def submit_order(self, **kw):  # noqa: ANN003, ANN201
        self.calls += 1
        raw = SimpleNamespace(id=f"alp-{self.calls}", symbol=kw["symbol"], side=kw["side"],
                              qty=kw["qty"], status="accepted", filled_qty="0",
                              filled_avg_price=None, client_order_id=kw.get("client_order_id"),
                              submitted_at="2026-12-20T10:00:00Z", filled_at=None)
        self.by_client[kw.get("client_order_id")] = raw
        if self.fail:
            raise TimeoutError("read timed out")              # order DID reach Alpaca
        return raw

    def get_order_by_client_order_id(self, cid):  # noqa: ANN001, ANN201
        return self.by_client[cid]


def _alpaca(api: _FakeAlpacaApi) -> AlpacaBroker:
    b = AlpacaBroker(api_key="k", secret_key="s")
    b._api, b._connected = api, True
    return b


def test_alpaca_sends_client_order_id() -> None:
    api = _FakeAlpacaApi(fail_after_accept=False)
    order = _alpaca(api).submit_order(Order("AAPL", OrderSide.BUY, 1, client_id="tai-abc"))
    assert api.by_client["tai-abc"].id == order.order_id == "alp-1"


def test_alpaca_ambiguous_error_adopts_existing_order() -> None:
    api = _FakeAlpacaApi(fail_after_accept=True)
    order = _alpaca(api).submit_order(Order("AAPL", OrderSide.BUY, 1, client_id="tai-xyz"))
    assert order.order_id == "alp-1" and order.status == OrderStatus.SUBMITTED
    assert order.submitted_at is not None and api.calls == 1


def test_engine_tags_orders_with_client_id() -> None:
    from tests.unit.test_limits import _engine
    eng, broker = _engine()
    eng.on_bar("AAPL", pd.DataFrame({"close": [100.0]}))
    (order,) = broker._orders.values()
    assert order.client_id and order.client_id.startswith(CLIENT_ID_PREFIX)
    eng.kill("t")
    assert all(o.client_id for o in broker._orders.values())


# ── bracket orders and broker-side fills ────────────────────

def test_alpaca_bracket_order_when_enabled() -> None:
    api = _FakeAlpacaApi(fail_after_accept=False)
    sent: dict = {}
    orig = api.submit_order

    def capture(**kw):  # noqa: ANN003, ANN202
        sent.update(kw)
        return orig(**kw)
    api.submit_order = capture  # type: ignore[method-assign]
    b = AlpacaBroker(api_key="k", secret_key="s", bracket_orders=True)
    b._api, b._connected = api, True
    o = b.submit_order(Order("AAPL", OrderSide.BUY, 10, client_id="tai-b",
                             stop_loss=95.123, take_profit=110.0))
    assert sent["order_class"] == "bracket" and sent["time_in_force"] == "gtc"
    assert sent["stop_loss"] == {"stop_price": "95.12"}
    assert sent["take_profit"] == {"limit_price": "110.00"}
    assert o.broker_exits is True

    sent.clear()                                             # fractional → plain order
    o2 = b.submit_order(Order("AAPL", OrderSide.BUY, 2.5, stop_loss=95, take_profit=110))
    assert "order_class" not in sent and o2.broker_exits is False


def test_alpaca_bracket_off_by_default(monkeypatch) -> None:
    monkeypatch.delenv("TRADING_ALPACA_BRACKET_ORDERS", raising=False)
    api = _FakeAlpacaApi(fail_after_accept=False)
    b = _alpaca(api)
    o = b.submit_order(Order("AAPL", OrderSide.BUY, 10, stop_loss=95, take_profit=110))
    assert o.broker_exits is False


def test_broker_managed_levels_are_not_raced() -> None:
    from trading_ai.engine.exits import ExitManager
    m = ExitManager()
    m.set_levels("AAPL", OrderSide.BUY, 100, 95, 110, broker_managed=True)
    closed: list[str] = []
    m.check([Position("AAPL", OrderSide.BUY, 10, 100.0, last_price=90.0)],
            lambda s: 90.0, lambda s, r: closed.append(s))
    assert closed == []


def test_recorder_adopts_broker_side_fills(store) -> None:
    broker = _paper()
    rec = TradeRecorder(store, broker_name="alpaca", mode="paper", book="alpaca:1")
    entry = Order("AAPL", OrderSide.BUY, 10, status=OrderStatus.FILLED, filled_qty=10,
                  filled_price=100.0)
    rec.record_order(entry)
    stop_leg = Order("AAPL", OrderSide.SELL, 10, status=OrderStatus.FILLED, filled_qty=10,
                     filled_price=95.0)                     # filled by Alpaca, not by us
    pending_leg = Order("AAPL", OrderSide.SELL, 10, status=OrderStatus.CANCELLED)
    broker.get_recent_orders = lambda since: [entry, stop_leg, pending_leg]  # type: ignore[method-assign]
    rec.sync(broker)
    assert rec.expected_positions() == {}
    (trade,) = store.recent_trades(book="alpaca:1")
    assert trade["gross_pnl"] == pytest.approx(-50.0)
    rec.sync(broker)                                         # idempotent
    assert len(store.recent_trades(book="alpaca:1")) == 1


def test_alpaca_close_cancels_open_legs_first() -> None:
    class Api(_FakeAlpacaApi):
        def __init__(self) -> None:
            super().__init__(False)
            self.cancelled: list[str] = []

        def list_orders(self, status=None, **kw):  # noqa: ANN001, ANN003, ANN201
            return [SimpleNamespace(id="leg-1", symbol="AAPL", side="sell", qty="10",
                                    status="new", filled_qty="0", filled_avg_price=None)]

        def cancel_order(self, oid):  # noqa: ANN001, ANN201
            self.cancelled.append(oid)

        def get_position(self, symbol):  # noqa: ANN001, ANN201
            return SimpleNamespace(symbol=symbol, side="long", qty="10", avg_entry_price="100",
                                   current_price="101", unrealized_pl="10", asset_class="us_equity")
    api = Api()
    b = _alpaca(api)
    b.close_position("AAPL")
    assert api.cancelled == ["leg-1"] and api.calls == 1
