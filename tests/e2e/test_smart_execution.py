"""
End-to-end: smart execution (TRADING_EXEC_MODE=smart, PR 91).

The engine's market orders become marketable limits, and big ones are split
into TWAP slices over several minutes. A TWAP lasts across engine cycles, so
these tests check the whole system while orders are half filled: the database
records each fill once against the engine's order, positions match the broker,
the reconciler doesn't pause on the in-between state, TCA has a row per child,
and the kill switch, a pause and a lost lease stop the remaining slices.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from tests.e2e.conftest import Checked
from tests.e2e.harness import PriceFeed, Stack, StackConfig
from trading_ai.core.models import SignalDirection
from trading_ai.execution import ExecutionConfig
from trading_ai.storage import schema as storage_schema

LONG = SignalDirection.LONG
# Every engine order (~5% of equity) is a 5-slice TWAP, one slice a minute; the
# harness runs 3 worker ticks 30 s apart per cycle, so a TWAP spans ~3 cycles.
SMART = ExecutionConfig(mode="smart", twap_min_notional=1_000.0, twap_slices=5,
                        twap_interval_s=60.0, limit_timeout_s=20.0, tick_interval_s=30.0)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: float) -> None:
        self.now += timedelta(**kw)


@pytest.fixture
def smart(make_system) -> Checked:  # type: ignore[no-untyped-def]
    return make_system(StackConfig(smart_exec=SMART, exec_clock=Clock()))  # type: ignore[no-any-return]


def _db_orders(s: Stack) -> list[dict]:  # type: ignore[type-arg]
    return list(reversed(s.store.recent_orders(book=s.book, limit=10_000)))


def _paper_fills(s: Stack) -> int:
    return len(s.paper.get_fills()) if hasattr(s.paper, "get_fills") else len(s.paper._fills)


def test_twap_order_fills_over_cycles_and_is_recorded_once(smart: Checked, feed: PriceFeed) -> None:
    s = smart.stack
    s.generators["AAPL"].push(LONG, stop_pct=0.2, reward_risk=5.0)
    s.cycle(feed)
    smart.check()
    parent = s.smart.working[0] if s.smart.working else None
    assert parent is not None, "expected a working TWAP after the first cycle"
    assert 0 < parent.filled_qty < parent.quantity

    for _ in range(4):           # the rest of the slices, across cycles
        s.cycle(feed)
        smart.check()            # positions == broker, fills <= order, cash conserved
        assert not s.engine.is_paused, s.engine.pause_reason
    assert not s.smart.working
    assert parent.status.value == "filled"
    assert parent.filled_qty == pytest.approx(parent.quantity)

    # The database has one order (the engine's), not one per child.
    orders = _db_orders(s)
    assert len(orders) == 1 and orders[0]["client_id"] == parent.client_id
    assert orders[0]["status"] == "filled"
    pos = {p.symbol: p.quantity for p in s.broker.get_positions()}
    assert pos["AAPL"] == pytest.approx(parent.quantity)
    # TCA: one row per child, ids traced to the parent.
    rows = s.tca.recent(limit=100)
    kids = sorted(r["child_client_id"] for r in rows)
    assert kids == [f"{parent.client_id}-s{i}" for i in range(1, 6)], kids


def test_kill_switch_mid_twap_stops_slices_and_flattens(smart: Checked, feed: PriceFeed) -> None:
    s = smart.stack
    s.generators["AAPL"].push(LONG, stop_pct=0.2, reward_risk=5.0)
    s.cycle(feed)
    assert s.smart.working
    smart.kill()
    fills_after_kill = _paper_fills(s)
    assert not s.smart.working
    for _ in range(4):
        s.cycle(feed)
    assert _paper_fills(s) == fills_after_kill, "child orders kept filling after the kill"
    assert s.broker.get_positions() == []
    smart.check()


@pytest.mark.parametrize("how", ["pause", "lease"])
def test_pause_or_lost_lease_stops_the_remaining_slices(smart: Checked, feed: PriceFeed,
                                                        how: str) -> None:
    s = smart.stack
    s.generators["AAPL"].push(LONG, stop_pct=0.2, reward_risk=5.0)
    s.cycle(feed)
    parent = s.smart.working[0]
    if how == "pause":
        smart.pause()
    else:
        s.lease.release()        # another engine could take the book now
    s.exec_ticks()
    assert not s.smart.working
    held = parent.filled_qty
    assert 0 < held < parent.quantity
    assert parent.status.value == "cancelled"
    if how == "lease":
        return                   # a real engine exits on a lost lease
    for _ in range(3):
        s.cycle(feed)
    smart.check()
    # The partial fill is the position, recorded once.
    pos = {p.symbol: p.quantity for p in s.broker.get_positions()}
    assert pos["AAPL"] == pytest.approx(held)
    with s.store.engine.connect() as conn:
        f = storage_schema.fills
        recorded = sum(r.quantity for r in conn.execute(select(f.c.quantity)))
    assert recorded == pytest.approx(held)


def test_restart_mid_twap_keeps_books_straight(smart: Checked, feed: PriceFeed) -> None:
    s = smart.stack
    s.generators["AAPL"].push(LONG, stop_pct=0.2, reward_risk=5.0)
    s.cycle(feed)
    assert s.smart.working
    s = smart.restart()          # stop() cancels the working children first
    for _ in range(3):
        s.cycle(feed)
    smart.check()
    assert not s.engine.is_paused, s.engine.pause_reason
