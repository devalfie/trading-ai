"""A crash between buying and saving the stop must not leave the position bare."""

from __future__ import annotations

from typing import Any

from sqlalchemy import create_engine

from tests.unit.test_decide import BAR
from tests.unit.test_limits import _engine
from tests.unit.test_live_data_guards import Provider, service
from trading_ai.core.models import OrderSide
from trading_ai.engine.exits import ExitManager
from trading_ai.storage.exits import ExitStore


def store(tmp_path: Any) -> ExitStore:
    return ExitStore(create_engine(f"sqlite:///{tmp_path}/x.db"), "paper:x")


def test_stop_is_restored_after_a_crash_before_it_was_saved(tmp_path: Any) -> None:
    eng, broker = _engine()
    eng.exits.attach_store(store(tmp_path))

    def crash(*_: Any, **__: Any) -> None:
        raise SystemExit("killed")

    eng._note_submission = crash                      # dies right after the order
    try:
        eng.on_bar("AAPL", BAR)
    except SystemExit:
        pass
    assert broker.get_position("AAPL") is not None

    again = ExitManager()
    again.attach_store(store(tmp_path))
    assert again.levels("AAPL") is None
    again.check(broker.get_positions(), broker.get_latest_price, lambda *_: None)
    levels = again.levels("AAPL")
    assert levels is not None and levels.stop_loss is not None
    assert store(tmp_path).load_intents() == []


def test_failed_order_leaves_nothing_to_adopt(tmp_path: Any) -> None:
    eng, broker = _engine()
    eng.exits.attach_store(store(tmp_path))

    def refuse(_order: Any) -> None:
        raise RuntimeError("rejected")

    broker.submit_order = refuse                      # type: ignore[method-assign]
    eng.on_bar("AAPL", BAR)
    assert store(tmp_path).load_intents() == []


def test_held_position_without_a_stop_is_reported_once_and_never_sold() -> None:
    eng, broker = _engine()
    broker.set_price("MSFT", 100.0)
    from trading_ai.core.models import Order
    broker.submit_order(Order(symbol="MSFT", side=OrderSide.BUY, quantity=1))  # by hand
    eng.check_exits()
    eng.check_exits()
    alerts = [a for a in eng.activity.recent() if a.level == "critical"]
    assert [a.symbol for a in alerts] == ["MSFT"]
    from trading_ai.notify.subscriber import NotifyingSubscriber
    sent: list[Any] = []

    class Catch:
        def send(self, alert: Any) -> bool:
            sent.append(alert)
            return True

    NotifyingSubscriber(Catch()).on_activity(alerts[0])
    assert [a.priority for a in sent] == ["urgent"]
    assert broker.get_position("MSFT") is not None


def test_stop_is_watched_before_the_first_bar_after_a_restart(tmp_path: Any) -> None:
    first, broker = _engine()
    broker.set_price("AAPL", 100.0)
    from trading_ai.core.models import Order
    broker.submit_order(Order(symbol="AAPL", side=OrderSide.BUY, quantity=1))
    first.exits.attach_store(store(tmp_path))
    first.exits.intend("AAPL", OrderSide.BUY, 100.0, 95.0, None)

    svc = service(Provider(), fetch_deadline=None)
    svc.engine._broker = broker                       # the restarted engine, same account
    svc.engine.exits.attach_store(store(tmp_path))
    svc.check_exits_between_bars()

    levels = svc.engine.exits.levels("AAPL")
    assert levels is not None and levels.stop_loss == 95.0
