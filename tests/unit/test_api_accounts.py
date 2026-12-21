"""?book= on the read endpoints and GET /accounts through create_app (v1.4)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from trading_ai.api.accounts import AccountsApi
from trading_ai.api.app import create_app
from trading_ai.api.config import ApiSettings
from trading_ai.api.history import HistorySource
from trading_ai.brokers.paper import PaperBroker
from trading_ai.core.models import TimeFrame
from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig
from trading_ai.storage import TradingStore
from trading_ai.storage.accounts import AccountsReader

READ = "r" * 40
H = {"Authorization": f"Bearer {READ}"}
NOW = datetime.now(UTC).replace(microsecond=0)


@pytest.fixture
def store(tmp_path):
    st = TradingStore(f"sqlite:///{tmp_path / 'api.db'}")
    st.start_run("r1", "paper", "paper", "paper:own")
    st.start_run("r2", "alpaca", "live", "alpaca:LIVE1")
    for d in range(3, 0, -1):
        ts = NOW - timedelta(days=d)
        st.record_balance(run_id="r1", book="paper:own", broker="paper", cash=1_000.0,
                          equity=1_000.0 + d, timestamp=ts)
        st.record_balance(run_id="r2", book="alpaca:LIVE1", broker="alpaca", cash=500.0,
                          equity=5_000.0 + 10 * (3 - d), timestamp=ts + timedelta(minutes=1))
    st.replace_positions("alpaca:LIVE1", "alpaca", [dict(
        symbol="MSFT", side="buy", quantity=2.0, avg_entry_price=300.0, last_price=310.0,
        market_value=620.0, unrealised_pnl=20.0)])
    yield st
    st.dispose()


@pytest.fixture
def client(store) -> TestClient:  # noqa: ANN001
    broker = PaperBroker(initial_capital=100_000.0)
    broker.connect()
    engine = DecisionEngine(broker=broker, signal_generators={},
                            config=EngineConfig(primary_timeframe=TimeFrame.D1),
                            initial_capital=100_000.0)
    history = HistorySource(store, book="paper:own")
    accounts = AccountsApi(AccountsReader(store), history)
    app = create_app(engine, ApiSettings(token=READ), history=history, accounts=accounts)
    return TestClient(app, client=("127.0.0.1", 50000))


def test_accounts_needs_a_token(client) -> None:  # noqa: ANN001
    assert client.get("/api/v1/accounts").status_code == 401


def test_accounts_lists_both_books(client) -> None:  # noqa: ANN001
    body = client.get("/api/v1/accounts", headers=H).json()
    assert body["default_book"] == "paper:own"
    assert {b["book"] for b in body["books"]} == {"paper:own", "alpaca:LIVE1"}
    assert body["consolidated"][0]["equity"] == pytest.approx(1_001 + 5_020)


def test_equity_without_book_is_unchanged(client) -> None:  # noqa: ANN001
    pts = client.get("/api/v1/equity?range=all", headers=H).json()["points"]
    assert [p["equity"] for p in pts] == [1_003, 1_002, 1_001]


def test_equity_for_another_book_and_all(client) -> None:  # noqa: ANN001
    pts = client.get("/api/v1/equity?range=all&book=alpaca:LIVE1", headers=H).json()["points"]
    assert [p["equity"] for p in pts] == [5_000, 5_010, 5_020]
    pts = client.get("/api/v1/equity?range=all&book=all", headers=H).json()["points"]
    assert pts[-1]["equity"] == pytest.approx(6_021)


def test_unknown_book_is_404(client) -> None:  # noqa: ANN001
    r = client.get("/api/v1/equity?book=alpaca:NOPE", headers=H)
    assert r.status_code == 404 and "unknown book" in r.json()["detail"]


def test_positions_for_another_book_come_from_storage(client) -> None:  # noqa: ANN001
    assert client.get("/api/v1/positions", headers=H).json() == []      # own broker
    [p] = client.get("/api/v1/positions?book=alpaca:LIVE1", headers=H).json()
    assert (p["symbol"], p["market_value"], p["unrealised_pnl"]) == ("MSFT", 620.0, 20.0)
    assert p["unrealised_pnl_pct"] == pytest.approx(20 / 600)


def test_daily_pnl_and_performance_by_book(client) -> None:  # noqa: ANN001
    days = client.get("/api/v1/pnl/daily?days=5&book=alpaca:LIVE1", headers=H).json()
    assert [d["pnl"] for d in days][:2] == [10, 10]
    perf = client.get("/api/v1/performance?book=alpaca:LIVE1", headers=H).json()
    assert [e["symbol"] for e in perf["exposure"]] == ["MSFT"]
    assert client.get("/api/v1/performance?book=all", headers=H).status_code == 200


def test_trades_by_book(client) -> None:  # noqa: ANN001
    r = client.get("/api/v1/trades?book=alpaca:LIVE1", headers=H)
    assert r.status_code == 200 and r.json()["items"] == []
    assert client.get("/api/v1/trades?book=all", headers=H).status_code == 200
