"""GET /api/v1/notices: what the phone's home screen says needs attention."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from trading_ai.api.notices import data_notices, drift_notices, notices_router
from trading_ai.engine.activity import ActivityLog
from trading_ai.funding.store import FundingStore
from trading_ai.governance.drift import ALERT_ACTION
from trading_ai.storage.store import TradingStore


def test_newest_backup_entry_decides() -> None:
    feed = ActivityLog()
    feed.record("backup_data", "on backup", level="warning", symbol="SPY")
    feed.record("backup_data", "on backup", level="warning", symbol="TLT")
    feed.record("backup_data", "back", level="info", symbol="SPY")
    feed.record("stale_data", "no price", level="warning", symbol="GLD")
    found = {n.key: n.title for n in data_notices(feed, datetime.now(UTC))}
    assert found == {"backup_prices": "Price source trouble: TLT",
                     "missing_prices": "Prices were missing for GLD"}


def test_old_entries_are_dropped() -> None:
    feed = ActivityLog()
    feed.record("stale_data", "no price", level="warning", symbol="GLD")
    assert data_notices(feed, datetime.now(UTC) + timedelta(days=4)) == []


def test_without_a_database_there_is_no_real_money_answer() -> None:
    app = FastAPI()
    app.include_router(notices_router(ActivityLog(), None))
    body = TestClient(app).get("/api/v1/notices").json()
    assert body["notices"] == [] and body["real_money"] is None


def test_an_empty_database_reads_as_locked_with_a_reason(tmp_path: Path) -> None:
    db = TradingStore(f"sqlite:///{tmp_path / 't.db'}").engine
    app = FastAPI()
    app.include_router(notices_router(ActivityLog(), db))
    body = TestClient(app).get("/api/v1/notices").json()
    assert body["notices"] == []
    assert body["real_money"]["locked"] is True
    assert body["real_money"]["reasons"][0].startswith("No forward paper record yet")


def test_a_recent_drift_alert_is_shown(tmp_path: Path) -> None:
    db = TradingStore(f"sqlite:///{tmp_path / 't.db'}").engine
    FundingStore(db).audit("engine", ALERT_ACTION, "ok", target="main:2026-12-01",
                           problems=["held SPY when the test did not"])
    found = drift_notices(db, datetime.now(UTC))
    assert found[0].key == "drift" and "held SPY" in found[0].detail
    assert drift_notices(db, datetime.now(UTC) + timedelta(days=8)) == []
