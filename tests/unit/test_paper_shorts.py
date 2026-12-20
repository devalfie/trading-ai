"""Paper broker short selling: positions, equity and buying power stay honest."""

from __future__ import annotations

import pytest

from trading_ai.brokers.paper import CommissionModel, PaperBroker, SlippageModel
from trading_ai.core.models import Order, OrderSide


def _broker() -> PaperBroker:
    b = PaperBroker(initial_capital=100_000.0, commission=CommissionModel(pct_fee=0.0),
                    slippage=SlippageModel(max_bps=0.0))
    b.connect()
    b.set_price("AAPL", 100.0)
    return b


def test_short_from_flat_records_a_liability() -> None:
    b = _broker()
    b.submit_order(Order("AAPL", OrderSide.SELL, 50))
    (pos,) = b.get_positions()
    assert pos.side == OrderSide.SELL and pos.quantity == 50
    acct = b.get_account()
    assert acct.cash == pytest.approx(105_000)
    assert acct.equity == pytest.approx(100_000)          # no fake profit
    assert acct.buying_power == pytest.approx(100_000)
    b.set_price("AAPL", 90.0)
    assert b.get_account().equity == pytest.approx(100_500)
    assert b.get_positions()[0].unrealised_pnl == pytest.approx(500)


def test_cover_and_flip() -> None:
    b = _broker()
    b.submit_order(Order("AAPL", OrderSide.SELL, 50))
    b.set_price("AAPL", 90.0)
    b.submit_order(Order("AAPL", OrderSide.BUY, 20))       # partial cover
    (pos,) = b.get_positions()
    assert pos.side == OrderSide.SELL and pos.quantity == 30 and pos.avg_entry_price == 100
    b.submit_order(Order("AAPL", OrderSide.BUY, 40))       # cover 30, go long 10
    (pos,) = b.get_positions()
    assert pos.side == OrderSide.BUY and pos.quantity == 10 and pos.avg_entry_price == 90
    assert b.get_account().equity == pytest.approx(100_500)
    b.submit_order(Order("AAPL", OrderSide.SELL, 10))
    assert b.get_positions() == []
    assert b.get_account().cash == pytest.approx(100_500)


def test_add_to_short_averages() -> None:
    b = _broker()
    b.submit_order(Order("AAPL", OrderSide.SELL, 10))
    b.set_price("AAPL", 110.0)
    b.submit_order(Order("AAPL", OrderSide.SELL, 10))
    (pos,) = b.get_positions()
    assert pos.quantity == 20 and pos.avg_entry_price == pytest.approx(105)


def test_short_proceeds_cannot_fund_new_longs() -> None:
    b = _broker()
    b.set_price("MSFT", 100.0)
    b.submit_order(Order("AAPL", OrderSide.SELL, 500))     # +50k cash, 50k liability
    with pytest.raises(Exception):
        b.submit_order(Order("MSFT", OrderSide.BUY, 1_200))  # 120k > 100k buying power
    b.submit_order(Order("AAPL", OrderSide.BUY, 500))       # covering is always allowed
    assert b.get_positions() == []


# ── persisted pause/kill, liveness, activity ids ────────────

def test_pause_and_kill_survive_restart(tmp_path) -> None:
    from tests.unit.test_limits import _engine
    from trading_ai.storage import TradingStore
    from trading_ai.storage.engine_state import EngineStateStore

    st = TradingStore(f"sqlite:///{tmp_path / 's.db'}")
    e1, _ = _engine()
    e1.attach_state_store(EngineStateStore(st.engine, "paper:main"))
    assert not e1.is_paused
    e1.kill("test kill")

    e2, _ = _engine()
    e2.attach_state_store(EngineStateStore(st.engine, "paper:main"))
    assert e2.is_paused and e2.risk_halted and "before restart" in e2.pause_reason
    e2.resume()

    e3, _ = _engine()
    e3.attach_state_store(EngineStateStore(st.engine, "paper:main"))
    assert not e3.is_paused and not e3.risk_halted
    st.dispose()


def test_healthz_fails_when_loop_stalls(monkeypatch) -> None:
    import time as _t

    from fastapi.testclient import TestClient

    from tests.unit.test_limits import _engine
    from trading_ai.api.app import create_app
    from trading_ai.api.config import ApiSettings

    eng, _ = _engine()
    c = TestClient(create_app(eng, ApiSettings(token="r" * 40)), client=("127.0.0.1", 1))
    assert c.get("/healthz").status_code == 200          # no loop yet: alive
    eng.heartbeat(max_age_seconds=10)
    assert c.get("/healthz").status_code == 200
    now = _t.monotonic()
    monkeypatch.setattr(_t, "monotonic", lambda: now + 11)
    assert c.get("/healthz").status_code == 503


def test_activity_ids_keep_increasing_across_restarts() -> None:
    from trading_ai.engine.activity import ActivityLog
    a = ActivityLog()
    last = a.record("pause", "x").id
    import time as _t
    _t.sleep(0.002)                                        # a real restart takes far longer
    b = ActivityLog()                                      # "restart"
    assert b.record("resume", "y").id > last
    ids = [b.record("order", str(i)).id for i in range(50)]
    assert ids == sorted(set(ids))
