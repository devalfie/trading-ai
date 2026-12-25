"""Expected price against fill price, kept for every market order."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime

import pandas as pd
import pytest

from tests.unit.test_limits import _engine
from trading_ai.core.models import Order, OrderSide, OrderStatus
from trading_ai.execution.cost_log import CostLog
from trading_ai.execution.quotes import Quote, default_quotes
from trading_ai.execution.tca import TcaStore
from trading_ai.storage import TradeRecorder, TradingStore


class _Quotes:
    def __init__(self, mid: float = 101.0, gate: threading.Event | None = None) -> None:
        self.mid, self.gate, self.calls = mid, gate, 0

    def get(self, symbol: str) -> Quote:
        self.calls += 1
        if self.gate is not None:
            self.gate.wait(5)
        return Quote(symbol, self.mid - 0.01, self.mid + 0.01, datetime.now(UTC))


def _store(tmp_path) -> TcaStore:
    return TcaStore(url=f"sqlite:///{tmp_path / 't.db'}", book="paper:t")


def _order(**kw: object) -> Order:
    order = Order("AAPL", OrderSide.BUY, 10)
    order.expected_price = 100.0
    for k, v in kw.items():
        setattr(order, k, v)
    return order


def test_records_decision_price_market_price_and_fill(tmp_path) -> None:
    store = _store(tmp_path)
    log = CostLog(store, _Quotes(101.0))
    order = _order(status=OrderStatus.SUBMITTED)
    log.observe(order)                                   # sent, not filled yet
    log.flush()
    assert store.recent() == []
    order.status, order.filled_qty, order.filled_price = OrderStatus.FILLED, 10.0, 102.01
    order.expected_price = None                          # re-read from the broker
    log.observe(order)
    log.flush()
    (row,) = store.recent()
    assert (row["arrival_mid"], row["slice_mid"], row["price"]) == (100.0, 101.0, 102.01)
    assert row["slippage_bps"] == pytest.approx(201.0)
    assert row["slice_slippage_bps"] == pytest.approx(100.0)
    assert row["cost_usd"] == pytest.approx(20.1)


def test_observe_does_not_wait_for_the_quote(tmp_path) -> None:
    gate = threading.Event()
    log = CostLog(_store(tmp_path), _Quotes(gate=gate))
    started = time.monotonic()
    for _ in range(3):
        log.observe(_order())
    assert time.monotonic() - started < 1.0
    gate.set()
    log.flush()


def test_skips_orders_without_a_decision_price(tmp_path) -> None:
    store = _store(tmp_path)
    quotes = _Quotes()
    log = CostLog(store, quotes)
    log.observe(_order(expected_price=None))
    log.flush()
    assert quotes.calls == 0 and store.recent() == []


def test_a_failed_quote_keeps_the_fill_and_stays_out_of_the_spread(tmp_path) -> None:
    store = _store(tmp_path)

    class Broken:
        def get(self, symbol: str) -> Quote:
            raise ConnectionError("no price")

    filled = dict(status=OrderStatus.FILLED, filled_qty=10.0, filled_price=101.0)
    for quotes in (Broken(), _Quotes(100.0)):
        log = CostLog(store, quotes)
        log.observe(_order(**filled))
        log.flush()
    row = store.recent()[-1]
    assert (row["quote_source"], row["price"], row["spread_bps"]) == ("none", 101.0, 0.0)
    assert row["slippage_bps"] == pytest.approx(100.0)
    total = store.summary()
    assert total["fills"] == 2
    assert total["avg_slice_slippage_bps"] == pytest.approx(100.0)
    assert total["avg_spread_bps"] == pytest.approx(2.0)


def test_a_failed_write_does_not_stop_the_log(tmp_path) -> None:
    store = _store(tmp_path)
    log = CostLog(store, _Quotes())
    filled = dict(status=OrderStatus.FILLED, filled_qty=1.0, filled_price=100.0)
    record, store.record = store.record, None            # type: ignore[assignment]
    log.observe(_order(**filled))
    log.flush()
    store.record = record                                # type: ignore[method-assign]
    log.observe(_order(**filled))
    log.flush()
    assert len(store.recent()) == 1


def test_cancelled_order_leaves_no_row(tmp_path) -> None:
    store = _store(tmp_path)
    log = CostLog(store, _Quotes())
    log.observe(_order(status=OrderStatus.CANCELLED))
    log.flush()
    assert store.recent() == []


def test_engine_orders_carry_the_price_it_expected() -> None:
    eng, broker = _engine()
    sent: list[tuple[str, float | None]] = []
    eng._bus.publish = lambda e: sent.append(  # type: ignore[method-assign]
        (e.order.side.value, e.order.expected_price)) if getattr(e, "order", None) else None
    eng.on_bar("AAPL", pd.DataFrame({"close": [100.0], "volume": [1e6]}))
    broker.set_price("AAPL", 110.0)
    eng.check_exits()
    buy, sell = sent[0], sent[-1]
    assert buy == ("buy", 100.0)
    assert sell[0] == "sell" and sell[1] is not None and sell[1] > 100.0


def test_kill_and_lost_reply_sales_carry_the_last_mark() -> None:
    eng, broker = _engine()
    sent: list[tuple[str, float | None]] = []
    eng._bus.publish = lambda e: sent.append(  # type: ignore[method-assign]
        (e.order.side.value, e.order.expected_price)) if getattr(e, "order", None) else None
    bar = pd.DataFrame({"close": [100.0], "volume": [1e6]})
    eng.on_bar("AAPL", bar)
    broker.set_price("AAPL", 101.0)
    eng.check_exits()
    eng.emergency_stop("test")
    assert sent[-1] == ("sell", pytest.approx(101.0, rel=0.01))

    lost = Order("AAPL", OrderSide.SELL, 1)          # settled later, never priced
    eng._close_marks = {"AAPL": (99.0, time.monotonic())}
    broker.settle_unknown = lambda: [(lost, True)]  # type: ignore[attr-defined]
    eng.settle_unknown()
    assert sent[-1] == ("sell", 99.0)

    eng._close_marks = {"AAPL": (42.0, time.monotonic() - 3600)}   # an earlier sale's
    lost = Order("AAPL", OrderSide.SELL, 1)
    eng.settle_unknown()
    assert sent[-1] == ("sell", None)


def test_kill_ignores_a_stale_mark() -> None:
    eng, _ = _engine()
    sent: list[float | None] = []
    eng.on_bar("AAPL", pd.DataFrame({"close": [100.0], "volume": [1e6]}))
    eng._seen_marks = {"AAPL": (55.0, time.monotonic() - 3600)}
    eng._bus.publish = lambda e: sent.append(  # type: ignore[method-assign]
        e.order.expected_price) if getattr(e, "order", None) else None
    eng.emergency_stop("test")
    assert sent == [None]


def test_recorder_feeds_the_log_end_to_end(tmp_path) -> None:
    db = TradingStore(f"sqlite:///{tmp_path / 'e.db'}")
    eng, broker = _engine()
    recorder = TradeRecorder(db, broker_name="paper", mode="paper", book="paper:t")
    recorder.start(["AAPL"], 100_000.0, eng._bus)
    store = TcaStore(engine=db.engine, book="paper:t")
    log = CostLog(store, default_quotes(broker))
    recorder.observers.append(log.observe)
    eng.on_bar("AAPL", pd.DataFrame({"close": [100.0], "volume": [1e6]}))
    log.flush()
    (row,) = store.recent()
    assert row["side"] == "buy" and row["arrival_mid"] == 100.0 and row["slippage_bps"] > 0
    db.dispose()
