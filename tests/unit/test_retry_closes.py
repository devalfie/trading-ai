"""
Closing a position when the broker misbehaves: an unreadable position is not
"no position", and a close that didn't happen is retried and reported.
Everything here goes through the real AlpacaBroker with a fake Alpaca behind it.
"""

from __future__ import annotations

import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest

from tests.unit.test_alpaca import _broker, _position, _raw_order, aenums
from tests.unit.test_alpaca_day_stops import Book
from tests.unit.test_damaged_database import GARBAGE, _replace
from tests.unit.test_limits import _Gen, _signal
from trading_ai.brokers.alpaca import AlpacaBroker
from trading_ai.core.exceptions import BrokerConnectionError
from trading_ai.core.models import (
    Order,
    OrderSide,
    OrderType,
    RiskParameters,
    SignalDirection,
    TimeFrame,
)
from trading_ai.engine import decision_engine as de
from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig
from trading_ai.engine.exits import ExitConfig
from trading_ai.notify.subscriber import NotifyingSubscriber
from trading_ai.runtime.lease import EngineLease
from trading_ai.runtime.service import ServiceConfig, SymbolResult, TradingService
from trading_ai.storage import TradingStore
from trading_ai.storage.engine_state import EngineStateStore

BAR = pd.DataFrame({"close": [100.0], "volume": [1e6]})


class Unavailable(Exception):
    status_code = 503


class Exchange(Book):
    """Sales fill at once unless ``shut``. Lookups, the list and submits can each fail."""

    def __init__(self) -> None:
        super().__init__()
        self.lookup_down = self.list_down = self.submit_down = self.shut = False

    def get_account(self) -> SimpleNamespace:
        return SimpleNamespace(id="a", cash="1000", equity="1000", buying_power="1000",
                               currency="USD")

    def get_open_position(self, symbol: str) -> SimpleNamespace:
        if self.lookup_down:
            raise Unavailable("service unavailable")
        return super().get_open_position(symbol)

    def get_all_positions(self) -> list[SimpleNamespace]:
        if self.list_down:
            raise Unavailable("service unavailable")
        return super().get_all_positions()

    def submit_order(self, order_data: Any) -> SimpleNamespace:
        if self.submit_down:
            raise SimpleRefusal("not now")
        raw = super().submit_order(order_data)
        if raw.order_type == aenums.OrderType.MARKET:
            if self.shut:
                self.resting[str(raw.id)] = raw
            else:
                self.positions.pop(order_data.symbol, None)
        return raw


class SimpleRefusal(Exception):
    status_code = 422


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    for call in (AlpacaBroker.get_positions, AlpacaBroker.submit_order):
        monkeypatch.setattr(call.retry, "sleep", lambda _s: None)  # type: ignore[attr-defined]


def rig(*symbols: str) -> tuple[Exchange, DecisionEngine]:
    api = Exchange()
    for s in symbols or ("AAPL",):
        api.positions[s] = _position(s, "2", "long")
    return api, engine_on(api)


def engine_on(api: Exchange, signal: Any = None) -> DecisionEngine:
    broker = _broker(api)
    broker._sleep = lambda _s: None
    return DecisionEngine(broker=broker,
                          signal_generators={"AAPL": _Gen(signal or _signal())},  # type: ignore[dict-item]
                          risk_params=RiskParameters(),
                          config=EngineConfig(primary_timeframe=TimeFrame.D1),
                          initial_capital=1000.0)


def sold(api: Exchange) -> list[str]:
    return [r.symbol for r in api.sent
            if r.side == aenums.OrderSide.SELL and getattr(r, "stop_price", None) is None]


def alerts(engine: DecisionEngine, text: str) -> list[Any]:
    return [a for a in engine.activity.recent() if a.level == "critical" and text in a.message]


# ── reading a position ──────────────────────────────────────

def test_a_failed_lookup_falls_back_to_the_list() -> None:
    api, engine = rig()
    api.lookup_down = True
    position = engine.broker.get_position("AAPL")
    assert position is not None and position.quantity == 2
    assert engine.broker.get_position("MSFT") is None


def test_an_unreadable_position_raises() -> None:
    api, engine = rig()
    api.lookup_down = api.list_down = True
    with pytest.raises(BrokerConnectionError):
        engine.broker.get_position("AAPL")
    with pytest.raises(BrokerConnectionError):
        engine.broker.close_position("AAPL")


def test_a_404_that_is_not_alpacas_answer_is_checked_against_the_list() -> None:
    api, engine = rig()

    def not_found(_symbol: str) -> Any:
        exc = Exception("<html>Not Found</html>")
        exc.status_code = 404  # type: ignore[attr-defined]
        raise exc

    api.get_open_position = not_found  # type: ignore[method-assign]
    assert engine.broker.get_position("AAPL") is not None


# ── the kill switch ─────────────────────────────────────────

def test_kill_sells_when_single_lookups_fail() -> None:
    """The fault the audit reproduced: nothing was sent and nobody was told."""
    api, engine = rig("AAPL", "MSFT")
    api.lookup_down = True
    engine.kill("test")
    assert sorted(sold(api)) == ["AAPL", "MSFT"]
    assert not engine.flattening and not alerts(engine, "could not close")


def test_kill_during_an_outage_alerts_once_then_finishes() -> None:
    api, engine = rig()
    api.lookup_down = api.list_down = True
    engine.kill("test")
    engine.retry_closes()
    assert engine.flattening and sold(api) == []
    (alert,) = alerts(engine, "could not close")
    told = NotifyingSubscriber(None).to_alert(alert)  # type: ignore[arg-type]
    assert told is not None and told.priority == "urgent" and "still holding" in told.title

    api.lookup_down = api.list_down = False
    engine.retry_closes()
    assert sold(api) == ["AAPL"] and not engine.flattening
    assert "finished" in engine.activity.recent()[0].message
    engine.retry_closes()
    assert sold(api) == ["AAPL"]


def test_a_kill_that_stays_stuck_reminds_every_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [0.0]
    monkeypatch.setattr(de.time, "monotonic", lambda: now[0])
    api, engine = rig()
    api.submit_down = True
    engine.kill("test")
    for minute in range(1, 122):
        now[0] = minute * 60.0
        engine.retry_closes()
    assert len(alerts(engine, "could not close AAPL")) == 3
    assert engine.broker.get_position("AAPL") is not None


def test_a_sale_waiting_for_the_open_is_not_sent_twice_but_is_followed() -> None:
    api, engine = rig()
    api.shut = True
    engine.kill("test")
    engine.retry_closes()
    engine.retry_closes()
    assert sold(api) == ["AAPL"] and engine.flattening
    assert not alerts(engine, "could not close")

    for order in api.resting.values():            # Alpaca drops the order unfilled
        order.status = aenums.OrderStatus.EXPIRED
    api.shut = False
    engine.retry_closes()
    assert sold(api) == ["AAPL", "AAPL"] and not engine.flattening


def test_kill_cancels_a_buy_still_waiting_to_fill() -> None:
    api, engine = rig()
    buy = _raw_order(symbol="MSFT", status=aenums.OrderStatus.NEW)
    api.resting[str(buy.id)] = buy
    engine.kill("test")
    assert buy.status == aenums.OrderStatus.CANCELED
    engine.retry_closes()
    assert sold(api) == ["AAPL"] and not engine.flattening


def test_a_buy_that_will_not_cancel_is_reported() -> None:
    api, engine = rig()
    buy = _raw_order(symbol="MSFT", status=aenums.OrderStatus.NEW)
    api.resting[str(buy.id)] = buy
    api.cancel_order_by_id = lambda _id: None  # type: ignore[method-assign]
    engine.kill("test")
    engine.retry_closes()
    assert alerts(engine, "the open MSFT buy order")


def test_an_unfinished_kill_carries_on_after_a_restart(tmp_path: Path) -> None:
    store = TradingStore(f"sqlite:///{tmp_path / 's.db'}")
    states = EngineStateStore(store.engine, "alpaca")
    api, first = rig()
    first.attach_state_store(states)
    api.submit_down = True
    first.kill("phone")

    api.submit_down = False
    second = engine_on(api)
    second.attach_state_store(states)
    assert second.flattening and second.is_paused and second.risk_halted
    assert (second.pause_reason or "").endswith("KILL: phone")
    second.retry_closes()
    assert sold(api) == ["AAPL"]

    third = engine_on(api)                         # finished: a new holding is left alone
    third.attach_state_store(states)
    api.positions["AAPL"] = _position("AAPL", "1", "long")
    third.retry_closes()
    assert third.is_paused and not third.flattening and sold(api) == ["AAPL"]
    store.dispose()


def test_resume_stops_the_selling(tmp_path: Path) -> None:
    store = TradingStore(f"sqlite:///{tmp_path / 's.db'}")
    api, engine = rig()
    engine.attach_state_store(EngineStateStore(store.engine, "alpaca"))
    api.submit_down = True
    engine.kill("test")
    engine.resume()
    api.submit_down = False
    engine.retry_closes()
    assert sold(api) == [] and not engine.flattening
    again = engine_on(api)
    again.attach_state_store(EngineStateStore(store.engine, "alpaca"))
    assert not again.flattening and not again.is_paused
    store.dispose()


# ── stop-losses and close signals ───────────────────────────

def test_a_failed_stop_loss_is_retried_even_while_paused() -> None:
    api, engine = rig()
    engine.exits.set_levels("AAPL", OrderSide.BUY, 100.0, 105.0, None)
    engine.pause("test")
    engine.broker.get_latest_price = lambda _s: 101.0  # type: ignore[method-assign]
    api.submit_down = True
    engine.check_exits()
    engine.check_exits()
    assert sold(api) == []
    (alert,) = alerts(engine, "Could not close AAPL")
    told = NotifyingSubscriber(None).to_alert(alert)  # type: ignore[arg-type]
    assert told is not None and told.priority == "urgent"
    assert len([a for a in engine.activity.recent() if a.kind == "exit"]) == 1

    api.submit_down = False
    engine.retry_closes()
    assert sold(api) == ["AAPL"]
    engine.retry_closes()
    assert sold(api) == ["AAPL"]


@pytest.mark.parametrize("paused", [False, True])
def test_a_failed_close_signal_is_retried_unless_paused(paused: bool) -> None:
    api = Exchange()
    api.positions["AAPL"] = _position("AAPL", "2", "long")
    engine = engine_on(api, replace(_signal(), direction=SignalDirection.CLOSE))
    api.submit_down = True
    engine.on_bar("AAPL", BAR)
    api.submit_down = False
    if paused:
        engine.pause("test")
    engine.retry_closes()
    assert sold(api) == ([] if paused else ["AAPL"])


def test_a_failed_reversal_close_opens_nothing() -> None:
    api = Exchange()
    api.positions["AAPL"] = _position("AAPL", "-2", "short")
    engine = engine_on(api)                        # a buy signal
    api.submit_down = True
    decision = engine.decide("AAPL", BAR, close_position=lambda s, why: engine._close_position(s))
    assert decision.order is None and decision.skipped == "could not close the old position"


def test_a_stop_that_already_sold_is_not_called_still_held() -> None:
    api, engine = rig()

    def gone(*_: Any, **__: Any) -> Any:
        api.positions.clear()
        raise RuntimeError("Alpaca does not show 2 AAPL to sell")

    engine.broker.close_position = gone  # type: ignore[method-assign]
    engine._close_position("AAPL", "stop-loss")
    assert not alerts(engine, "still held")
    assert engine._unclosed == {}


# ── the run loop ────────────────────────────────────────────

def service(engine: DecisionEngine, **kw: Any) -> TradingService:
    return TradingService(engine, None, config=ServiceConfig(timeframe=TimeFrame.D1), **kw)


def test_the_run_loop_retries_with_exit_checks_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ServiceConfig, "housekeeping_every", 1e9)
    api, engine = rig()
    engine.exits.config = ExitConfig(check_seconds=0)
    api.submit_down = True
    engine.kill("test")
    api.submit_down = False
    svc = service(engine)
    svc._sleep = lambda _s: svc.stop()             # one turn of the loop
    svc.scheduler.due = lambda _now: []            # type: ignore[method-assign]
    svc.run_forever()
    assert sold(api) == ["AAPL"]


def test_without_the_lease_nothing_is_retried() -> None:
    api, engine = rig()
    api.submit_down = True
    engine.kill("test")
    api.submit_down = False
    service(engine, lease=SimpleNamespace(held=False))._retry_closes()
    assert sold(api) == []


@pytest.mark.parametrize("killed", [True, False])
def test_a_damaged_database_does_not_stop_the_retries(killed: bool, tmp_path: Path) -> None:
    """The lease lives in the database, so it runs out soon after the file breaks."""
    db = tmp_path / "t.db"
    store = TradingStore(f"sqlite:///{db}")
    lease = EngineLease(store.engine, "b", ttl_seconds=0.3)
    lease.acquire()
    api, engine = rig()
    svc = service(engine, lease=lease,
                  recorder=SimpleNamespace(store=store, sync=lambda broker: None))
    store.dispose()
    _replace(db, GARBAGE)
    lost = threading.Event()
    lease.start_heartbeat(on_lost=lambda why: lost.set())
    try:
        assert lost.wait(10) and not lease.held
        svc.check_database()
        api.submit_down = True
        if killed:
            engine.kill("test")
        else:
            engine._close_position("AAPL", "stop-loss")
        svc._retry_closes()
        assert sold(api) == []
        api.submit_down = False
        svc._retry_closes()
        assert sold(api) == ["AAPL"]
    finally:
        lease.stop_heartbeat()


def test_closing_everything_on_exit_tries_again() -> None:
    api, engine = rig()
    api.submit_down = True
    svc = service(engine)

    def wait(_seconds: float) -> None:
        api.submit_down = False

    svc._sleep = wait
    svc.close(flatten=True)
    assert sold(api) == ["AAPL"] and not engine.flattening


def test_a_day_is_not_lost_when_the_position_cannot_be_read(
        monkeypatch: pytest.MonkeyPatch) -> None:
    api, engine = rig()
    api.lookup_down = api.list_down = True
    svc = service(engine)
    monkeypatch.setattr(svc, "_fetch", lambda sym, now: (BAR, None))
    monkeypatch.setattr("trading_ai.runtime.service.closed_bars", lambda df, *a, **k: df)
    monkeypatch.setattr(svc, "_behind", lambda *a: None)
    result = svc._process_symbol("AAPL", svc._now())
    assert result.broker_failed and not result.no_data

    retried: list[str] = []
    monkeypatch.setattr(svc.scheduler, "retry", lambda s, at: retried.append(s))
    monkeypatch.setattr(svc.calendar, "is_open", lambda s, at: True)
    svc._retry_daily(SimpleNamespace(results=[  # type: ignore[arg-type]
        result, SymbolResult("MSFT", "error")]))
    assert retried == ["AAPL"]


def test_an_unreadable_position_never_lets_a_sale_through() -> None:
    api, engine = rig()
    api.lookup_down = api.list_down = True
    with pytest.raises(Exception, match="does not show"):
        engine.broker.submit_order(Order("AAPL", OrderSide.SELL, 2, OrderType.MARKET))
    assert api.sent == []
