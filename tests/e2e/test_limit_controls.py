"""
End-to-end: bounded limit controls from the phone (PR 74).

The .env limits are ceilings. A phone with the control token may tighten them
at once and loosen them back only after the waiting period. Every request is
audited, overrides survive restarts, ``GET /risk`` shows the values the engine
really enforces, and a lowered limit really blocks orders.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.e2e.conftest import Checked
from tests.e2e.harness import CONTROL_TOKEN, READ_TOKEN, PriceFeed, Stack, StackConfig
from trading_ai.core.models import SignalDirection

LONG = SignalDirection.LONG
DELAY = timedelta(hours=1)


class Clock:
    """A clock the test moves forward (the waiting period is at least 15 minutes)."""

    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def controlled(make_system, clock: Clock) -> Checked:  # type: ignore[no-untyped-def]
    return make_system(StackConfig(loosen_delay=DELAY, controls_clock=clock))  # type: ignore[no-any-return]


def _change(s: Stack, token: str = CONTROL_TOKEN, **changes: float) -> Any:
    return s.client.post("/api/v1/controls/limits", headers=s.auth(token),
                         json={"changes": changes})


def _limit(s: Stack, name: str) -> dict[str, Any]:
    limits = s.get("/api/v1/controls/limits")["limits"]
    return next(x for x in limits if x["field"] == name)


def _orders(s: Stack) -> int:
    return len(s.store.recent_orders(book=s.book))


def _audit(s: Stack) -> list[dict[str, Any]]:
    return list(reversed(s.audit.entries(1000, "limits.")))   # oldest first


def test_tighten_blocks_orders_now_and_loosen_waits(controlled: Checked, feed: PriceFeed,
                                                     clock: Clock) -> None:
    s = controlled.stack
    ceiling = s.engine.limits.max_order_value

    # Tighten: applied at once, everywhere the engine and phone look.
    r = _change(s, max_order_value=500.0)
    assert r.status_code == 200, r.text
    assert [c["state"] for c in r.json()["changes"]] == ["applied"]
    assert s.engine.limits.max_order_value == 500.0
    assert s.get("/api/v1/risk")["limits"]["max_order_value"] == 500.0
    assert _limit(s, "max_order_value")["value"] == 500.0
    assert _limit(s, "max_order_value")["ceiling"] == ceiling

    # The engine really enforces it.
    s.generators["AAPL"].push(LONG)
    s.cycle(feed)
    controlled.check()
    assert _orders(s) == 0 and s.broker.get_positions() == []
    assert s.get("/api/v1/risk")["recent_rejections"][-1]["symbol"] == "AAPL"

    # Loosen back to the ceiling: pending for the waiting period, still blocking.
    r = _change(s, max_order_value=ceiling)
    change = r.json()["changes"][0]
    assert change["state"] == "pending"
    assert datetime.fromisoformat(change["effective_at"]) == clock.now + DELAY
    assert _limit(s, "max_order_value")["pending"]["value"] == ceiling
    clock.advance(DELAY - timedelta(minutes=1))
    s.generators["AAPL"].push(LONG)
    s.cycle(feed)
    assert _orders(s) == 0
    assert s.engine.limits.max_order_value == 500.0

    # After the waiting period the next cycle applies it and orders flow again.
    clock.advance(timedelta(minutes=2))
    s.generators["AAPL"].push(LONG)
    s.cycle(feed)
    controlled.check()
    assert s.engine.limits.max_order_value == ceiling
    assert s.get("/api/v1/risk")["limits"]["max_order_value"] == ceiling
    assert _limit(s, "max_order_value")["pending"] is None
    assert _orders(s) == 1

    # Each step is audited with who did it and the old and new values.
    rows = _audit(s)
    assert [e["action"] for e in rows] == [
        "limits.tighten", "limits.loosen_requested", "limits.loosen_applied"]
    assert all(e["target"] == "max_order_value" for e in rows)
    assert all(e["actor"].startswith("phone-control") for e in rows)
    detail = [e.get("detail") or e for e in rows]
    assert detail[0]["old"] == ceiling and detail[0]["new"] == 500.0
    assert detail[2]["old"] == 500.0 and detail[2]["new"] == ceiling


def test_overrides_and_pending_loosens_survive_restart(controlled: Checked, feed: PriceFeed,
                                                       clock: Clock) -> None:
    s = controlled.stack
    assert _change(s, max_orders_per_day=1, daily_loss_limit_pct=0.02).status_code == 200
    assert _change(s, daily_loss_limit_pct=0.025).json()["changes"][0]["state"] == "pending"

    s = controlled.restart()
    # The restarted engine enforces the override before any phone call.
    assert s.engine.limits.max_orders_per_day == 1
    assert s.engine.gate.limits.max_orders_per_day == 1
    assert s.engine.breaker.limits.daily_loss_limit_pct == 0.02
    risk = s.get("/api/v1/risk")["limits"]
    assert risk["max_orders_per_day"] == 1 and risk["daily_loss_limit_pct"] == 0.02
    assert _limit(s, "daily_loss_limit_pct")["pending"]["value"] == 0.025

    # A loosen that came due while the engine was down is applied at startup.
    s.stop()
    clock.advance(DELAY + timedelta(minutes=1))
    s = controlled.stack = Stack(controlled.db_url, controlled.cfg)
    assert s.engine.breaker.limits.daily_loss_limit_pct == 0.025
    assert s.engine.limits.max_orders_per_day == 1
    assert _audit(s)[-1]["action"] == "limits.loosen_applied"

    # Orders per day = 1 really stops the second order of the day.
    s.generators["AAPL"].push(LONG)
    s.generators["MSFT"].push(LONG)
    s.cycle(feed)
    controlled.check()
    assert _orders(s) == 1 and len(s.broker.get_positions()) == 1
    rejected = s.get("/api/v1/risk")["recent_rejections"]
    assert rejected and "day" in rejected[-1]["reason"].lower(), rejected


def test_phone_limit_requests_are_checked(controlled: Checked, clock: Clock) -> None:
    s = controlled.stack
    ceiling = s.engine.limits.max_position_value

    # A read-only phone can see limits but not change them.
    assert s.client.get("/api/v1/controls/limits", headers=s.auth(READ_TOKEN)).status_code == 200
    assert _change(s, READ_TOKEN, max_position_value=1000.0).status_code == 403
    assert s.client.post("/api/v1/controls/limits",
                         json={"changes": {"max_position_value": 1.0}}).status_code == 401
    # Above the ceiling, unknown limits and bad numbers are refused; nothing changes.
    assert _change(s, max_position_value=ceiling * 2).status_code == 422
    assert _change(s, no_such_limit=1.0).status_code == 422
    assert _change(s, max_orders_per_day=2.5).status_code == 422
    assert _change(s, daily_loss_limit_pct=1.5).status_code == 422
    assert _change(s, max_order_value=100.0, max_position_value=ceiling * 2).status_code == 422
    assert s.engine.limits.max_order_value != 100.0     # all-or-nothing
    assert _audit(s) == []

    # Cancel a pending loosen: audited, the tight value stays, a second cancel is 404.
    _change(s, max_position_value=1000.0)
    _change(s, max_position_value=2000.0)
    url = "/api/v1/controls/limits/pending/max_position_value"
    assert s.client.delete(url, headers=s.auth(READ_TOKEN)).status_code == 403
    assert s.client.delete(url, headers=s.auth(CONTROL_TOKEN)).status_code == 204
    assert s.client.delete(url, headers=s.auth(CONTROL_TOKEN)).status_code == 404
    clock.advance(DELAY * 2)
    s.bounded.tick()
    assert s.engine.limits.max_position_value == 1000.0
    assert [e["action"] for e in _audit(s)] == [
        "limits.tighten", "limits.loosen_requested", "limits.loosen_cancelled"]
