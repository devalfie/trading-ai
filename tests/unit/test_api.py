"""
tests/unit/test_api.py
======================
Private phone API: auth, network allow-list, contract shape, pause/resume.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from trading_ai.api.app import create_app
from trading_ai.api.config import ApiConfigError, ApiSettings
from trading_ai.api.trades import trades_from_fills
from trading_ai.brokers.paper import PaperBroker
from trading_ai.core.models import Fill, Order, OrderSide, OrderType, TimeFrame
from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig

READ = "r" * 40
CONTROL = "c" * 40
T0 = datetime(2026, 12, 1, 14, 30, tzinfo=UTC)


def _fill(side: OrderSide, qty: float, price: float, minutes: int, sym: str = "AAPL",
          commission: float = 0.0) -> Fill:
    return Fill(order_id="o", symbol=sym, side=side, quantity=qty, price=price,
                commission=commission, timestamp=T0 + timedelta(minutes=minutes))


@pytest.fixture
def broker() -> PaperBroker:
    b = PaperBroker(initial_capital=100_000.0)
    b.connect()
    return b


@pytest.fixture
def engine(broker: PaperBroker) -> DecisionEngine:
    return DecisionEngine(broker=broker, signal_generators={},
                          config=EngineConfig(primary_timeframe=TimeFrame.D1),
                          initial_capital=100_000.0)


def _client(engine: DecisionEngine, control: str | None = CONTROL,
            client_ip: str = "127.0.0.1") -> TestClient:
    settings = ApiSettings(token=READ, control_token=control)
    return TestClient(create_app(engine, settings), client=(client_ip, 50000))


def _h(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ── settings safety ──────────────────────────────────────────

def test_short_token_refused() -> None:
    with pytest.raises(ApiConfigError):
        ApiSettings(token="short")


def test_control_token_must_differ() -> None:
    with pytest.raises(ApiConfigError):
        ApiSettings(token=READ, control_token=READ)


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.20", "8.8.8.8", "myhost.example"])
def test_public_bind_hosts_refused(host: str) -> None:
    with pytest.raises(ApiConfigError):
        ApiSettings(token=READ, host=host)


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "100.101.102.103"])
def test_private_bind_hosts_allowed(host: str) -> None:
    ApiSettings(token=READ, host=host)


# ── auth & network ───────────────────────────────────────────

def test_missing_and_wrong_token_get_401(engine: DecisionEngine) -> None:
    c = _client(engine)
    assert c.get("/api/v1/account").status_code == 401
    assert c.get("/api/v1/account", headers=_h("x" * 40)).status_code == 401


def test_non_private_client_blocked_even_with_token(engine: DecisionEngine) -> None:
    c = _client(engine, client_ip="203.0.113.9")
    assert c.get("/api/v1/account", headers=_h(READ)).status_code == 403


def test_tailscale_client_allowed(engine: DecisionEngine) -> None:
    c = _client(engine, client_ip="100.90.1.2")
    assert c.get("/api/v1/status", headers=_h(READ)).status_code == 200


def test_docs_not_served(engine: DecisionEngine) -> None:
    c = _client(engine)
    assert c.get("/docs").status_code == 404
    assert c.get("/openapi.json").status_code == 404


# ── contract shape ───────────────────────────────────────────

def test_account_matches_contract(engine: DecisionEngine) -> None:
    body = _client(engine).get("/api/v1/account", headers=_h(READ)).json()
    for key in ("account_id", "currency", "cash", "equity", "buying_power", "total_pnl",
                "daily_pnl", "current_drawdown", "mode", "as_of"):
        assert key in body
    assert body["mode"] == "paper"
    assert body["equity"] == pytest.approx(100_000.0)
    assert body["as_of"].endswith("Z")


def test_positions_and_trades_after_round_trip(engine: DecisionEngine, broker: PaperBroker) -> None:
    broker.set_price("AAPL", 100.0)
    broker.submit_order(Order(symbol="AAPL", side=OrderSide.BUY, quantity=10,
                              order_type=OrderType.MARKET))
    c = _client(engine)

    pos = c.get("/api/v1/positions", headers=_h(READ)).json()
    assert isinstance(pos, list) and len(pos) == 1
    assert pos[0]["symbol"] == "AAPL" and pos[0]["side"] == "buy"
    for key in ("quantity", "avg_entry_price", "last_price", "market_value",
                "unrealised_pnl", "stop_loss", "take_profit", "opened_at"):
        assert key in pos[0]

    broker.set_price("AAPL", 110.0)
    broker.submit_order(Order(symbol="AAPL", side=OrderSide.SELL, quantity=10,
                              order_type=OrderType.MARKET))
    page = c.get("/api/v1/trades", headers=_h(READ)).json()
    assert page["next_cursor"] is None
    assert len(page["items"]) == 1
    t = page["items"][0]
    assert t["side"] == "buy" and t["quantity"] == 10
    assert t["net_pnl"] > 0 and "pnl_pct" in t
    assert t["exit_time"].endswith("Z")


def test_trades_cursor_pagination(engine: DecisionEngine, broker: PaperBroker) -> None:
    for i in range(5):
        broker._fills.append(_fill(OrderSide.BUY, 1, 100, i * 10))
        broker._fills.append(_fill(OrderSide.SELL, 1, 101, i * 10 + 5))
    c = _client(engine)
    seen: list[str] = []
    cursor = None
    while True:
        params = {"limit": 2} | ({"cursor": cursor} if cursor else {})
        page = c.get("/api/v1/trades", headers=_h(READ), params=params).json()
        seen += [t["trade_id"] for t in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert len(seen) == 5 and len(set(seen)) == 5
    assert c.get("/api/v1/trades", headers=_h(READ), params={"cursor": "!!"}).status_code == 400


def test_no_order_routes_and_money_only_under_funding(engine: DecisionEngine) -> None:
    """Guard rail: the phone can never place orders, and every route that can
    change anything is on this exact list. Adding one must be deliberate."""
    routes = create_app(engine, ApiSettings(token=READ)).routes
    paths = {r.path for r in routes}
    assert not any("order" in p for p in paths)
    for p in paths:
        if any(w in p for w in ("deposit", "withdraw", "transfer")):
            assert p.startswith("/api/v1/funding/")
    writes = {r.path for r in routes if set(getattr(r, "methods", ())) - {"GET", "HEAD"}}
    assert writes == {
        "/api/v1/control/pause", "/api/v1/control/resume", "/api/v1/control/kill",
        "/api/v1/funding/transfers", "/api/v1/funding/transfers/{transfer_id}/confirm",
        "/api/v1/funding/transfers/{transfer_id}/cancel",
    }


# ── pause / resume ───────────────────────────────────────────

def test_read_token_cannot_pause(engine: DecisionEngine) -> None:
    c = _client(engine)
    assert c.post("/api/v1/control/pause", headers=_h(READ)).status_code == 403
    assert not engine.is_paused


def test_controls_disabled_without_control_token(engine: DecisionEngine) -> None:
    c = _client(engine, control=None)
    assert c.post("/api/v1/control/pause", headers=_h(READ)).status_code == 403
    assert c.get("/api/v1/status", headers=_h(READ)).json()["controls_enabled"] is False


def test_pause_and_resume(engine: DecisionEngine) -> None:
    c = _client(engine)
    r = c.post("/api/v1/control/pause", headers=_h(CONTROL), json={"reason": "holiday"})
    assert r.status_code == 200 and r.json()["paused"] is True
    assert engine.is_paused and engine.pause_reason == "holiday"
    assert c.get("/api/v1/status", headers=_h(READ)).json()["paused"] is True

    r = c.post("/api/v1/control/resume", headers=_h(CONTROL))
    assert r.json()["paused"] is False and not engine.is_paused


# ── FIFO trade pairing ───────────────────────────────────────

def test_fifo_partial_close_and_flip() -> None:
    fills = [
        _fill(OrderSide.BUY, 10, 100, 0, commission=1.0),
        _fill(OrderSide.BUY, 10, 110, 1),
        _fill(OrderSide.SELL, 25, 120, 2, commission=2.5),  # closes both lots, opens 5 short
        _fill(OrderSide.BUY, 5, 115, 3),                    # closes the short
    ]
    trades = trades_from_fills(fills)
    assert [(t.side, t.quantity, t.entry_price, t.exit_price) for t in trades] == [
        (OrderSide.BUY, 10, 100, 120),
        (OrderSide.BUY, 10, 110, 120),
        (OrderSide.SELL, 5, 120, 115),
    ]
    assert trades[0].commission == pytest.approx(1.0 + 1.0)   # all of lot 1 + 10/25 of exit
    assert trades[2].gross_pnl == pytest.approx(25.0)


def test_fifo_symbols_independent() -> None:
    fills = [_fill(OrderSide.BUY, 1, 10, 0, "A"), _fill(OrderSide.SELL, 1, 20, 1, "B")]
    assert trades_from_fills(fills) == []


def test_account_adds_pounds_only_for_a_dollar_account_with_a_rate(
        engine: DecisionEngine) -> None:
    from datetime import date

    from trading_ai.data.fx import Rate

    rate = Rate(1.25, date(2026, 12, 23))

    class Pounds:
        def current(self) -> Rate:
            return rate

    plain = _client(engine).get("/api/v1/account", headers=_h(READ)).json()
    assert plain["gbp"] is None
    app = create_app(engine, ApiSettings(token=READ), pounds=Pounds())  # type: ignore[arg-type]
    client = TestClient(app, client=("127.0.0.1", 50000))
    body = client.get("/api/v1/account", headers=_h(READ)).json()
    assert body["equity"] == plain["equity"]
    assert body["gbp"]["equity"] == round(plain["equity"] / 1.25, 2)
    assert body["gbp"]["rate_date"] == "2026-12-23"
