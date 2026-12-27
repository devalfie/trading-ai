"""Day stops resting at Alpaca: placed, moved, cancelled before a sale, never doubled."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from tests.unit.test_alpaca import FakeTradingClient, _broker, _position, _raw_order, aenums
from trading_ai.brokers.alpaca import STOP_PREFIX, AlpacaBroker
from trading_ai.core.exceptions import OrderRejectedError
from trading_ai.core.models import Order, OrderSide


class Book(FakeTradingClient):
    """Keeps resting stops, holds their shares, and can fill one as it is cancelled."""

    def __init__(self) -> None:
        super().__init__()
        self.resting: dict[str, SimpleNamespace] = {}
        self.fills_on_cancel = False
        self.log: list[str] = []

    def submit_order(self, order_data: Any) -> SimpleNamespace:
        stop = getattr(order_data, "stop_price", None)
        symbol = order_data.symbol
        if order_data.side == aenums.OrderSide.SELL:
            reserved = sum(float(o.qty) for o in self.resting.values()
                           if o.symbol == symbol and o.status == aenums.OrderStatus.NEW)
            owned = float(self.positions[symbol].qty) if symbol in self.positions else 0.0
            if reserved and reserved + float(order_data.qty) > owned + 1e-9:
                raise RuntimeError("insufficient qty available")    # as Alpaca does
        self.sent.append(order_data)
        raw = _raw_order(id=uuid.uuid4(), symbol=symbol, side=order_data.side,
                         qty=str(order_data.qty), client_order_id=order_data.client_order_id,
                         order_type=aenums.OrderType.STOP if stop else aenums.OrderType.MARKET,
                         stop_price=str(stop) if stop else None,
                         status=aenums.OrderStatus.NEW,
                         time_in_force=order_data.time_in_force,
                         submitted_at=datetime.now(UTC))
        self.log.append(f"{'stop' if stop else 'market'} {symbol}")
        if stop:
            self.resting[str(raw.id)] = raw
        return raw

    def get_orders(self, filter: Any = None) -> list[SimpleNamespace]:  # noqa: A002
        return [o for o in self.resting.values() if o.status == aenums.OrderStatus.NEW]

    def get_order_by_id(self, order_id: str) -> SimpleNamespace:
        return self.resting[order_id]

    def cancel_order_by_id(self, order_id: str) -> None:
        self.log.append("cancel")
        if self.resting[order_id].status != aenums.OrderStatus.NEW:
            return                                                  # already final
        self.resting[order_id].status = (aenums.OrderStatus.FILLED if self.fills_on_cancel
                                         else aenums.OrderStatus.CANCELED)


def held(qty: str = "0.5", **kw: Any) -> tuple[Book, AlpacaBroker]:
    api = Book()
    api.positions["AAPL"] = _position("AAPL", qty, "long")
    broker = _broker(api, **kw)
    broker._sleep = lambda seconds: None
    return api, broker


def test_places_one_day_stop_and_leaves_it_alone() -> None:
    api, broker = held()
    assert broker.sync_protective_stops({"AAPL": 95.123}) == 1
    assert broker.sync_protective_stops({"AAPL": 95.123}) == 0
    (req,) = api.sent
    assert req.stop_price == 95.12 and req.qty == 0.5
    assert req.time_in_force == aenums.TimeInForce.DAY
    assert req.client_order_id.startswith(STOP_PREFIX)


def test_moves_the_stop_by_cancelling_first() -> None:
    api, broker = held()
    broker.sync_protective_stops({"AAPL": 95})
    broker.sync_protective_stops({"AAPL": 97})
    assert api.log == ["stop AAPL", "cancel", "stop AAPL"]


@pytest.mark.parametrize("sell", ["close", "submit"])
def test_stop_is_cancelled_before_any_other_sell(sell: str) -> None:
    api, broker = held()
    broker.sync_protective_stops({"AAPL": 95})
    if sell == "close":
        broker.close_position("AAPL")
    else:
        broker.submit_order(Order("AAPL", OrderSide.SELL, 0.5))
    assert api.log == ["stop AAPL", "cancel", "market AAPL"]


def test_stop_is_lifted_for_an_add_on_buy_then_resized() -> None:
    api, broker = held()
    broker.sync_protective_stops({"AAPL": 95})
    broker.submit_order(Order("AAPL", OrderSide.BUY, 0.5))
    api.positions["AAPL"] = _position("AAPL", "1.0", "long")
    broker.sync_protective_stops({"AAPL": 95})
    assert api.log == ["stop AAPL", "cancel", "market AAPL", "stop AAPL"]
    assert api.sent[-1].qty == 1.0


def test_no_second_sale_if_the_stop_filled_first() -> None:
    api, broker = held("2")
    broker.sync_protective_stops({"AAPL": 95})
    api.fills_on_cancel = True
    with pytest.raises(OrderRejectedError):
        broker.submit_order(Order("AAPL", OrderSide.SELL, 2))
    assert api.log == ["stop AAPL", "cancel"]


def test_orphan_stop_is_cancelled() -> None:
    api, broker = held()
    broker.sync_protective_stops({"AAPL": 95})
    api.positions.clear()
    broker.sync_protective_stops({"AAPL": 95})
    assert api.log == ["stop AAPL", "cancel"]


def test_can_be_turned_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRADING_ALPACA_DAY_STOPS", "0")
    api, broker = held()
    assert broker.sync_protective_stops({"AAPL": 95}) == 0 and api.sent == []


def test_recorder_follows_a_stop_filled_while_the_engine_was_off(tmp_path: Any) -> None:
    from trading_ai.core.models import OrderStatus, OrderType
    from trading_ai.engine.reconciliation import Reconciler
    from trading_ai.storage.recorder import TradeRecorder
    from trading_ai.storage.store import TradingStore

    store = TradingStore(f"sqlite:///{tmp_path}/t.db")
    buy = Order("AAPL", OrderSide.BUY, 1, order_id="b1", status=OrderStatus.FILLED,
                filled_qty=1, filled_price=100)
    stop = Order("AAPL", OrderSide.SELL, 1, order_type=OrderType.STOP, order_id="s1",
                 stop_price=95, status=OrderStatus.SUBMITTED)

    class Broker:
        status = stop
        positions: list[Any] = []

        def get_open_orders(self, symbol: str | None = None) -> list[Order]:
            return [self.status] if self.status.status == OrderStatus.SUBMITTED else []

        def get_recent_orders(self, since: Any) -> list[Order]:
            return []

        def get_order_status(self, order_id: str) -> Order:
            return self.status

        def get_positions(self) -> list[Any]:
            return self.positions

        def get_account(self) -> Any:
            return SimpleNamespace(account_id="a", cash=0, equity=0, buying_power=0,
                                   currency="USD")

    broker = Broker()
    first = TradeRecorder(store, broker_name="alpaca", mode="paper", book="alpaca:a")
    first.start(["AAPL"], 1000, None)
    first.record_order(buy)
    first.sync(broker)                                   # the resting stop is saved

    broker.status = Order("AAPL", OrderSide.SELL, 1, order_type=OrderType.STOP, order_id="s1",
                          status=OrderStatus.FILLED, filled_qty=1, filled_price=95)
    second = TradeRecorder(store, broker_name="alpaca", mode="paper", book="alpaca:a")
    second.start(["AAPL"], 1000, None)
    second.sync(broker)                                  # as main.py does before reconciling
    paused: list[str] = []
    rec = Reconciler(broker, expected=second.expected_positions, on_mismatch=paused.append)
    assert rec.startup().ok
    rec.check()
    rec.check()
    assert paused == []


def test_a_stop_filling_during_the_sync_is_not_replaced() -> None:
    api, broker = held("2")
    broker.sync_protective_stops({"AAPL": 95})
    listed = api.get_orders

    def fill_after_the_first_read(filter: Any = None) -> list[SimpleNamespace]:  # noqa: A002
        out = [SimpleNamespace(**vars(o)) for o in listed(filter)]
        for o in api.resting.values():
            o.status = aenums.OrderStatus.FILLED
        api.positions.clear()
        return out

    api.get_orders = fill_after_the_first_read  # type: ignore[method-assign]
    assert broker.sync_protective_stops({"AAPL": 97}) == 0
    assert api.log == ["stop AAPL", "cancel"]


@pytest.mark.parametrize(("qty", "left"), [(2.0, None), (2.0, "1"), (0.5, None)])
def test_no_sale_of_shares_alpaca_no_longer_holds(qty: float, left: str | None) -> None:
    api, broker = held(str(qty))
    broker.sync_protective_stops({"AAPL": 95})
    (stop,) = api.resting.values()                 # fills after the engine read 'held'
    stop.status = aenums.OrderStatus.FILLED
    if left is None:
        api.positions.clear()
    else:
        api.positions["AAPL"] = _position("AAPL", left, "long")
    with pytest.raises(OrderRejectedError):
        broker.submit_order(Order("AAPL", OrderSide.SELL, qty))
    assert api.log == ["stop AAPL"]


def test_stop_filling_between_the_close_and_the_sale_sells_nothing() -> None:
    api, broker = held("2")                        # the path the kill switch takes
    read = api.get_open_position

    def read_then_gone(symbol: str) -> SimpleNamespace:
        out = read(symbol)
        api.positions.clear()
        return out

    api.get_open_position = read_then_gone  # type: ignore[method-assign]
    assert broker.close_all_positions() == [] and api.sent == []


# ── review findings on PRs 125-127 ──────────────────────────

def test_stop_sync_on_another_thread_cannot_slip_into_a_close() -> None:
    import threading

    api, broker = held()
    broker.sync_protective_stops({"AAPL": 95})
    other = threading.Thread(target=broker.sync_protective_stops, args=({"AAPL": 95},))
    cancel = api.cancel_order_by_id

    def cancel_then_let_the_other_thread_run(order_id: str) -> None:
        cancel(order_id)
        if not other.is_alive() and other.ident is None:
            other.start()
            other.join(0.3)            # without a shared lock it re-places the stop here

    api.cancel_order_by_id = cancel_then_let_the_other_thread_run  # type: ignore[method-assign]
    broker.close_position("AAPL")
    other.join(5)
    assert api.log[:3] == ["stop AAPL", "cancel", "market AAPL"]


def test_one_refused_close_does_not_stop_the_kill() -> None:
    api, broker = held()
    api.positions["MSFT"] = _position("MSFT", "1", "long")
    submit = api.submit_order

    def refuse_aapl(order_data: Any) -> SimpleNamespace:
        if order_data.symbol == "AAPL":
            raise RuntimeError("refused")
        return submit(order_data)

    api.submit_order = refuse_aapl  # type: ignore[method-assign]
    assert [o.symbol for o in broker.close_all_positions()] == ["MSFT"]


def test_lasting_stops_are_off_unless_asked_for(monkeypatch) -> None:
    monkeypatch.delenv("TRADING_ALPACA_LASTING_STOPS", raising=False)
    api, broker = held("3")
    broker.sync_protective_stops({"AAPL": 95})
    assert api.sent[0].time_in_force == aenums.TimeInForce.DAY
    monkeypatch.setenv("TRADING_ALPACA_LASTING_STOPS", "1")
    assert held("3")[1]._lasting_stops


def test_whole_shares_get_a_stop_that_outlasts_the_day() -> None:
    api, broker = held("3", lasting_stops=True)
    assert broker.sync_protective_stops({"AAPL": 95}) == 1
    (req,) = api.sent
    assert req.time_in_force == aenums.TimeInForce.GTC and req.qty == 3
