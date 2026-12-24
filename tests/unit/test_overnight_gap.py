"""The risk report's overnight-gap figure."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_limits import _engine
from trading_ai.api.app import create_app
from trading_ai.api.config import ApiSettings
from trading_ai.api.safety_view import overnight_gap_loss
from trading_ai.core.models import Order, OrderSide, Position


def _pos(symbol: str, side: OrderSide, qty: float, price: float) -> Position:
    return Position(symbol, side, qty, price, last_price=price)


def test_counts_long_holdings_but_not_cash_funds_or_shorts() -> None:
    held = [_pos("AAPL", OrderSide.BUY, 10, 100.0), _pos("SGOV", OrderSide.BUY, 50, 100.0),
            _pos("MSFT", OrderSide.SELL, 5, 100.0)]
    assert overnight_gap_loss(held) == pytest.approx(200.0)
    assert overnight_gap_loss([]) == 0.0


def test_risk_endpoint_reports_it() -> None:
    eng, broker = _engine()
    broker.submit_order(Order("AAPL", OrderSide.BUY, 100))
    client = TestClient(create_app(eng, ApiSettings(token="r" * 40)), client=("127.0.0.1", 1))
    body = client.get("/api/v1/risk", headers={"Authorization": "Bearer " + "r" * 40}).json()
    assert body["overnight_gap_drop"] == 0.2
    assert body["overnight_gap_loss"] == pytest.approx(2000.0, rel=0.01)
    assert body["overnight_gap_loss_pct"] == pytest.approx(0.02, rel=0.01)
