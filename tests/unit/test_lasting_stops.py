"""Repros for the lasting-stop draft (from the stop-loss thread)."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

from tests.unit.test_runtime_service import Provider, service

pytest.importorskip("alpaca")

from alpaca.common.exceptions import APIError  # noqa: E402

from tests.unit.test_alpaca import _position, aenums  # noqa: E402
from tests.unit.test_alpaca_day_stops import Book, held  # noqa: E402
from trading_ai.brokers.alpaca import STOP_RENEW_AFTER  # noqa: E402
from trading_ai.core.models import Order, OrderSide  # noqa: E402
from trading_ai.storage.recorder import TradeRecorder  # noqa: E402
from trading_ai.storage.store import TradingStore  # noqa: E402


def test_start_applies_splits_before_checking_stops() -> None:
    svc = service(Provider(), fetch_deadline=None)
    eng, broker = svc.engine, svc.engine.broker
    broker.set_price("AAPL", 100.0)
    eng.on_bar("AAPL", pd.DataFrame({"close": [100.0], "volume": [1e6]}))
    held = broker.get_positions()[0].quantity
    broker.set_price("AAPL", 25.0)                  # 4-for-1 while the laptop was off
    svc.adjustments = [lambda now: eng.exits.hold("AAPL")]   # what SplitAdjuster does first
    svc._sell_what_fell_while_off()
    assert broker.get_positions() and broker.get_positions()[0].quantity == held


def test_stops_placed_at_start_are_recorded_at_once() -> None:
    svc = service(Provider(), fetch_deadline=None)
    synced: list[str] = []
    svc.engine.sync_broker_stops = lambda: 1        # a lasting stop was just placed
    svc._sync = lambda: synced.append("sync")
    svc._sell_what_fell_while_off()
    assert synced == ["sync"]


# ── lasting and day stops together ──────────────────────────


def _stops(api: Book) -> list[tuple[str, float, float]]:
    """Open stops as (time in force, quantity, price)."""
    return sorted((o.time_in_force.value, float(o.qty), float(o.stop_price))
                  for o in api.get_orders())


def test_a_mixed_position_splits_between_a_lasting_and_a_day_stop() -> None:
    api, broker = held("1.4")
    assert broker.sync_protective_stops({"AAPL": 95}) == 2
    assert broker.sync_protective_stops({"AAPL": 95}) == 0
    assert _stops(api) == [("day", 0.4, 95.0), ("gtc", 1.0, 95.0)]   # never more than held


def test_moving_the_stop_replaces_both_and_never_doubles() -> None:
    api, broker = held("1.4")
    broker.sync_protective_stops({"AAPL": 95})
    broker.sync_protective_stops({"AAPL": 97})
    assert _stops(api) == [("day", 0.4, 97.0), ("gtc", 1.0, 97.0)]


def test_selling_releases_both_stops_first() -> None:
    api, broker = held("1.4")
    broker.sync_protective_stops({"AAPL": 95})
    broker.submit_order(Order(symbol="AAPL", side=OrderSide.SELL, quantity=1.4))
    assert _stops(api) == []
    assert api.log[-1].startswith("market")


def test_a_split_resizes_and_reprices_the_stop() -> None:
    api, broker = held("1")
    broker.sync_protective_stops({"AAPL": 100})
    api.positions["AAPL"] = _position("AAPL", "4", "long")
    broker.sync_protective_stops({"AAPL": 25})
    assert _stops(api) == [("gtc", 4.0, 25.0)]


def test_a_symbol_on_hold_has_its_stale_lasting_stop_cancelled() -> None:
    api, broker = held("2")
    broker.sync_protective_stops({"AAPL": 95})
    broker.sync_protective_stops({})           # what the engine sends for a held symbol
    assert _stops(api) == []


def test_a_lasting_stop_is_renewed_before_alpaca_drops_it() -> None:
    api, broker = held("2")
    broker.sync_protective_stops({"AAPL": 95})
    (resting,) = api.get_orders()
    resting.submitted_at = datetime.now(UTC) - STOP_RENEW_AFTER - timedelta(days=1)
    assert broker.sync_protective_stops({"AAPL": 95}) == 1
    assert _stops(api) == [("gtc", 2.0, 95.0)]
    assert STOP_RENEW_AFTER < timedelta(days=90)


def test_an_unconfirmed_cancel_places_nothing() -> None:
    api, broker = held("2")
    broker.sync_protective_stops({"AAPL": 95})
    api.cancel_order_by_id = lambda order_id: None          # never confirmed
    assert broker.sync_protective_stops({"AAPL": 97}) == 0
    assert _stops(api) == [("gtc", 2.0, 95.0)]


def test_a_refused_lasting_stop_falls_back_to_a_day_stop(monkeypatch) -> None:
    api, broker = held("2")
    send = api.submit_order

    def no_gtc(order_data):
        if order_data.time_in_force == aenums.TimeInForce.GTC:
            raise APIError('{"code": 42210000, "message": "no"}', SimpleNamespace(
                response=SimpleNamespace(status_code=422), request=None))
        return send(order_data)

    monkeypatch.setattr(api, "submit_order", no_gtc)
    assert broker.sync_protective_stops({"AAPL": 95}) == 1
    assert _stops(api) == [("day", 2.0, 95.0)]


def test_a_lost_reply_never_leads_to_a_second_stop(monkeypatch) -> None:
    api, broker = held("2")
    send = api.submit_order

    def lose_reply(order_data):
        send(order_data)                                     # it did arrive
        raise TimeoutError("read timed out")

    monkeypatch.setattr(api, "submit_order", lose_reply)
    broker.sync_protective_stops({"AAPL": 95})
    broker.sync_protective_stops({"AAPL": 95})
    assert _stops(api) == [("gtc", 2.0, 95.0)]


def test_a_stop_that_filled_while_off_is_recorded_on_restart(tmp_path) -> None:
    api, broker = held("2")
    broker.sync_protective_stops({"AAPL": 95})
    store = TradingStore(f"sqlite:///{tmp_path / 't.db'}")
    before = TradeRecorder(store, book="live", broker_name="alpaca", mode="paper")
    before._adopt_open_orders(broker)                        # what sync() does at once
    (stop,) = api.get_orders()
    stop.status, stop.filled_qty, stop.filled_avg_price = (
        aenums.OrderStatus.FILLED, "2", "95")
    api.positions.clear()                                    # sold while nothing ran

    after = TradeRecorder(store, book="live", broker_name="alpaca", mode="paper")
    after.sync(broker)
    assert store.open_orders("live") == []
    assert [f["quantity"] for f in store.fills_for_book("live")] == [2.0]


def test_a_stop_filling_between_the_two_reads_is_not_replaced(monkeypatch) -> None:
    api, broker = held("2")
    broker.sync_protective_stops({"AAPL": 95})
    (stop,) = api.get_orders()
    read = api.get_all_positions

    def fill_then_read():
        positions = read()                       # the shares as they were ...
        stop.status = aenums.OrderStatus.FILLED  # ... then the stop sells them
        api.positions.clear()
        return positions

    monkeypatch.setattr(api, "get_all_positions", fill_then_read)
    assert broker.sync_protective_stops({"AAPL": 97}) == 0
    assert api.get_orders() == []
