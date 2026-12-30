"""v1.5: the loss floor and broker-held stops as the phone sees them."""

from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from trading_ai.api.app import create_app
from trading_ai.api.config import ApiSettings
from trading_ai.api.safety_view import CACHE_SECONDS, SafetyView
from trading_ai.brokers.paper import PaperBroker
from trading_ai.core.models import Order, OrderSide, OrderType, TimeFrame
from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig

TOKEN = "r" * 40


def _engine() -> DecisionEngine:
    broker = PaperBroker(initial_capital=100_000.0)
    broker.connect()
    return DecisionEngine(broker=broker, signal_generators={},
                          config=EngineConfig(primary_timeframe=TimeFrame.D1),
                          initial_capital=100_000.0)


def _get(engine: DecisionEngine, path: str):  # type: ignore[no-untyped-def]
    client = TestClient(create_app(engine, ApiSettings(token=TOKEN)), client=("127.0.0.1", 1))
    return client.get(path, headers={"Authorization": f"Bearer {TOKEN}"}).json()


def _stop(symbol: str, client_id: str) -> Order:
    return Order(symbol=symbol, side=OrderSide.SELL, order_type=OrderType.STOP, quantity=1.0,
                 stop_price=90.0, client_id=client_id)


def test_status_reports_the_floor() -> None:
    engine = _engine()
    engine.portfolio_snapshot()  # records the high
    status = _get(engine, "/api/v1/status")
    assert status["drawdown_floor"] == 0.20
    assert status["floor_blocked"] is False

    real = engine.broker.get_account
    engine.broker.get_account = lambda: SimpleNamespace(  # type: ignore
        equity=real().equity * 0.75)
    status = _get(engine, "/api/v1/status")
    assert status["drawdown_from_high"] == 0.25
    assert status["floor_blocked"] is True


def test_positions_mark_stops_resting_at_the_broker() -> None:
    engine = _engine()
    broker = engine.broker
    broker.set_price("AAPL", 100.0)  # type: ignore[attr-defined]
    broker.submit_order(Order(symbol="AAPL", side=OrderSide.BUY,
                             order_type=OrderType.MARKET, quantity=1.0))
    assert _get(engine, "/api/v1/positions")[0]["broker_stop"] is False

    broker.sync_protective_stops = lambda levels: 0  # type: ignore[attr-defined]
    broker.get_open_orders = lambda symbol=None: [_stop("AAPL", "stop-tai-1")]  # type: ignore[method-assign]
    assert _get(engine, "/api/v1/positions")[0]["broker_stop"] is True


def test_answers_are_cached_and_failures_stay_quiet() -> None:
    calls = []
    now = [0.0]

    def fail(symbol: str | None = None) -> list[Order]:
        calls.append(1)
        raise ConnectionError("down")

    broker = SimpleNamespace(sync_protective_stops=None, get_open_orders=fail)
    view = SafetyView(SimpleNamespace(broker=broker), clock=lambda: now[0])
    assert view.broker_stop_symbols() == set()
    assert view.broker_stop_symbols() == set()
    assert len(calls) == 1
    now[0] = CACHE_SECONDS + 1
    view.broker_stop_symbols()
    assert len(calls) == 2


def test_an_empty_equity_reading_is_unknown_not_a_total_loss() -> None:
    engine = _engine()
    engine.portfolio_snapshot()  # records the high
    engine.broker.get_account = lambda: SimpleNamespace(equity=0.0)  # type: ignore
    view = SafetyView(engine)
    assert view.drawdown_from_high() is None
    assert view.floor_blocks(view.drawdown_from_high()) is False


def test_positions_say_how_much_of_a_holding_is_protected_while_off() -> None:
    engine = _engine()
    broker = engine.broker
    broker.set_price("AAPL", 100.0)  # type: ignore[attr-defined]
    broker.submit_order(Order(symbol="AAPL", side=OrderSide.BUY,
                             order_type=OrderType.MARKET, quantity=1.4))
    lasting, today = _stop("AAPL", "stop-tai-1"), _stop("AAPL", "stop-tai-2")
    lasting.time_in_force, today.quantity = "gtc", 0.4
    broker.sync_protective_stops = lambda levels: 0  # type: ignore[attr-defined]
    broker.get_open_orders = lambda symbol=None: [lasting, today]  # type: ignore[method-assign]
    (position,) = _get(engine, "/api/v1/positions")
    assert position["quantity"] == 1.4
    assert position["lasting_stop_quantity"] == 1.0      # partly protected, and says so
