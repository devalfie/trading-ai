"""
End-to-end: signals → orders → risk gate → exits → database → phone API.

Each test drives a whole stack (see harness.py) and checks the system-wide
invariants after every step.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from tests.e2e.conftest import Checked
from tests.e2e.harness import READ_TOKEN, PriceFeed, StackConfig
from trading_ai.core.models import SignalDirection
from trading_ai.risk.limits import TradingLimits

LONG = SignalDirection.LONG


def test_long_signal_becomes_order_position_and_history(system: Checked, feed: PriceFeed) -> None:
    s = system.stack
    s.generators["AAPL"].push(LONG, stop_pct=0.03, reward_risk=2.0)
    result = s.cycle(feed)
    system.check()

    assert [sig.symbol for sig in result.signals] == ["AAPL"]
    orders = s.store.recent_orders(book=s.book)
    assert len(orders) == 1
    assert orders[0]["status"] == "filled" and orders[0]["client_id"].startswith("tai-")

    positions = s.get("/api/v1/positions")
    assert [p["symbol"] for p in positions] == ["AAPL"]
    entry = positions[0]["avg_entry_price"]
    # The phone sees the levels the engine enforces.
    assert positions[0]["stop_loss"] == pytest.approx(entry * 0.97, rel=0.01)
    assert positions[0]["take_profit"] == pytest.approx(entry * 1.06, rel=0.01)

    account = s.get("/api/v1/account")
    assert account["open_positions"] == 1
    assert account["equity"] == pytest.approx(s.broker.get_account().equity)

    kinds = [a["kind"] for a in s.get("/api/v1/activity")]
    assert "order" in kinds or "fill" in kinds, kinds
    assert s.get("/api/v1/equity", range="1d")["points"], "equity curve should have a point"


def test_take_profit_exit_records_a_winning_trade(system: Checked, feed: PriceFeed) -> None:
    s = system.stack
    s.generators["AAPL"].push(LONG, stop_pct=0.02, reward_risk=2.0)
    s.cycle(feed)
    system.check()

    result = s.cycle(feed, moves={"AAPL": 0.06})  # through the +4% target
    system.check()
    assert result.exits == ["AAPL"]
    assert s.broker.get_position("AAPL") is None
    assert s.get("/api/v1/positions") == []

    trades = s.get("/api/v1/trades")["items"]
    assert len(trades) == 1 and trades[0]["symbol"] == "AAPL"
    assert trades[0]["net_pnl"] > 0

    perf = s.get("/api/v1/performance")
    assert perf["trades"] == 1 and perf["win_rate"] == 1.0
    assert perf["realised_pnl"] == pytest.approx(trades[0]["net_pnl"], abs=0.01)

    days = s.get("/api/v1/pnl/daily", days=2)
    today = datetime.now(UTC).date().isoformat()
    assert days[0]["date"] == today and days[0]["trades"] == 1
    assert days[0]["realised_pnl"] == pytest.approx(trades[0]["net_pnl"], abs=0.01)

    assert any(a["kind"] == "exit" for a in s.get("/api/v1/activity"))


def test_stop_loss_on_gap_down_records_a_losing_trade(system: Checked, feed: PriceFeed) -> None:
    s = system.stack
    s.generators["MSFT"].push(LONG, stop_pct=0.02)
    s.cycle(feed)
    result = s.cycle(feed, moves={"MSFT": -0.05})  # gaps through the stop
    system.check()

    assert result.exits == ["MSFT"]
    trades = s.get("/api/v1/trades")["items"]
    assert len(trades) == 1 and trades[0]["net_pnl"] < 0
    assert s.get("/api/v1/performance")["win_rate"] == 0.0


def test_pre_trade_gate_blocks_oversized_order(make_system, feed: PriceFeed) -> None:  # type: ignore[no-untyped-def]
    system = make_system(StackConfig(limits=TradingLimits(max_order_value=500.0)))
    s = system.stack
    s.generators["AAPL"].push(LONG)
    s.cycle(feed)
    system.check()

    assert s.broker.get_positions() == []
    assert s.store.recent_orders(book=s.book) == []
    risk = s.get("/api/v1/risk")
    assert risk["recent_rejections"], risk
    assert risk["recent_rejections"][-1]["symbol"] == "AAPL"
    assert any(a["kind"] == "blocked" for a in s.get("/api/v1/activity"))


def test_circuit_breaker_trips_pauses_and_resume_rebases(make_system, feed: PriceFeed) -> None:  # type: ignore[no-untyped-def]
    system = make_system(StackConfig(limits=TradingLimits(daily_loss_limit_pct=0.005)))
    s = system.stack
    s.generators["AAPL"].push(LONG, stop_pct=0.30)  # wide stop: the gap hits equity, not the stop
    s.cycle(feed)
    result = s.cycle(feed, moves={"AAPL": -0.20})
    system.check()

    assert result.tripped, "a 20% gap on a ~5% position is ~1% of equity: over the 0.5% limit"
    status = s.get("/api/v1/status")
    assert status["paused"] and "circuit breaker" in status["pause_reason"]
    assert s.get("/api/v1/risk")["circuit_breaker"]["tripped"] is True

    # Paused: signals are still made, but no order is placed.
    n_orders = len(s.store.recent_orders(book=s.book))
    s.generators["MSFT"].push(LONG)
    assert s.cycle(feed).signals
    assert len(s.store.recent_orders(book=s.book)) == n_orders

    system.resume()
    system.check()
    assert s.get("/api/v1/status")["paused"] is False
    assert s.get("/api/v1/risk")["circuit_breaker"]["tripped"] is False
    s.generators["MSFT"].push(LONG)
    s.cycle(feed)
    system.check()
    assert s.broker.get_position("MSFT") is not None


def test_controls_need_the_control_token_and_are_audited(system: Checked, feed: PriceFeed) -> None:
    s = system.stack
    # The read token can't pause; the phone gets 403 and nothing changes.
    r = s.client.post("/api/v1/control/pause", headers=s.auth(READ_TOKEN), json={})
    assert r.status_code == 403
    assert s.get("/api/v1/status")["paused"] is False

    system.pause()
    s.generators["AAPL"].push(LONG)
    s.cycle(feed)
    system.check()
    assert s.broker.get_positions() == [], "paused engine must not trade"

    system.resume()
    s.generators["AAPL"].push(LONG)
    s.generators["MSFT"].push(LONG)
    s.cycle(feed)
    system.check()
    assert len(s.broker.get_positions()) == 2

    # Kill needs the typed confirmation.
    r = s.client.post("/api/v1/control/kill", headers=s.auth(s.settings.control_token or ""),
                      json={"confirm": "kill"})
    assert r.status_code == 400
    system.controls["control.kill"] += 1  # refused attempts are audited too
    assert len(s.broker.get_positions()) == 2

    system.kill()
    s.cycle(feed)
    system.check()
    assert s.broker.get_positions() == []
    status = s.get("/api/v1/status")
    assert status["paused"] and status["pause_reason"].startswith("KILL")
    results = [(e["action"], e["result"]) for e in s.audit.entries(50, "control.")]
    assert ("control.kill", "refused") in results and ("control.kill", "ok") in results

    # After a kill nothing trades until an explicit resume.
    s.generators["AAPL"].push(LONG)
    s.cycle(feed)
    assert s.broker.get_positions() == []
