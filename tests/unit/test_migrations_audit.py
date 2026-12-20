"""Schema migrations and the control-action audit log."""

from __future__ import annotations

import sqlite3

import pandas as pd
from fastapi.testclient import TestClient
from sqlalchemy import inspect

from tests.unit.test_limits import _engine
from trading_ai.api.app import create_app
from trading_ai.api.config import ApiSettings
from trading_ai.core.models import Order, OrderSide, OrderStatus
from trading_ai.storage import TradeRecorder, TradingStore
from trading_ai.storage import schema as s
from trading_ai.storage.audit import AuditLog

V1_ORDERS = """CREATE TABLE orders (order_id VARCHAR(64) PRIMARY KEY, run_id VARCHAR(64) NOT NULL,
 book VARCHAR(128) NOT NULL, broker VARCHAR(32) NOT NULL, mode VARCHAR(16) NOT NULL,
 symbol VARCHAR(32) NOT NULL, side VARCHAR(8) NOT NULL, order_type VARCHAR(16) NOT NULL,
 quantity FLOAT NOT NULL, limit_price FLOAT, stop_price FLOAT, time_in_force VARCHAR(8),
 status VARCHAR(16) NOT NULL, filled_qty FLOAT NOT NULL, filled_price FLOAT,
 commission FLOAT NOT NULL, slippage FLOAT NOT NULL, signal_id VARCHAR(64), notes TEXT,
 submitted_at DATETIME, filled_at DATETIME, created_at DATETIME NOT NULL,
 updated_at DATETIME NOT NULL)"""


def test_v1_database_is_migrated(tmp_path) -> None:
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute(V1_ORDERS)
    con.execute("CREATE TABLE schema_info (key VARCHAR(64) PRIMARY KEY, value VARCHAR(255) NOT NULL)")
    con.execute("INSERT INTO schema_info VALUES ('schema_version', '1')")
    con.commit()
    con.close()

    store = TradingStore(f"sqlite:///{path}")
    cols = {c["name"] for c in inspect(store.engine).get_columns("orders")}
    assert "client_id" in cols
    with store.engine.connect() as conn:
        v = conn.execute(s.schema_info.select()).mappings().one()["value"]
    assert int(v) == s.SCHEMA_VERSION

    rec = TradeRecorder(store, broker_name="paper", mode="paper", book="b")
    rec.record_order(Order("AAPL", OrderSide.BUY, 1, client_id="tai-1",
                           status=OrderStatus.SUBMITTED))
    assert store.recent_orders(1)[0]["client_id"] == "tai-1"
    store.dispose()
    TradingStore(f"sqlite:///{path}").dispose()   # re-open: no second migration


def test_fresh_database_at_current_version(tmp_path) -> None:
    store = TradingStore(f"sqlite:///{tmp_path / 'new.db'}")
    with store.engine.connect() as conn:
        assert int(conn.execute(s.schema_info.select()).mappings().one()["value"]) == s.SCHEMA_VERSION
    store.dispose()


def test_control_actions_are_audited(tmp_path) -> None:
    store = TradingStore(f"sqlite:///{tmp_path / 'a.db'}")
    audit = AuditLog(store.engine)
    eng, _ = _engine()
    eng.on_bar("AAPL", pd.DataFrame({"close": [100.0]}))
    ctl = "c" * 40
    c = TestClient(create_app(eng, ApiSettings(token="r" * 40, control_token=ctl), audit=audit),
                   client=("127.0.0.1", 1))
    h = {"Authorization": f"Bearer {ctl}"}
    c.post("/api/v1/control/pause", json={"reason": "lunch"}, headers=h)
    c.post("/api/v1/control/kill", json={"confirm": "nope"}, headers=h)
    c.post("/api/v1/control/kill", json={"confirm": "KILL"}, headers=h)
    c.post("/api/v1/control/resume", headers=h)
    rows = audit.entries(10, action_prefix="control.")
    assert [(r["action"], r["result"]) for r in rows] == [
        ("control.resume", "ok"), ("control.kill", "ok"),
        ("control.kill", "refused"), ("control.pause", "ok")]
    assert rows[-1]["detail"]["reason"] == "lunch" and rows[-1]["actor"] == "phone-control"
    store.dispose()


def test_audit_failure_never_raises(tmp_path) -> None:
    store = TradingStore(f"sqlite:///{tmp_path / 'b.db'}")
    audit = AuditLog(store.engine)
    store.engine.dispose()
    (tmp_path / "b.db").unlink()
    (tmp_path / "b.db").mkdir()   # make the path unusable
    audit.record("cli", "control.kill")  # logs critical, doesn't raise
