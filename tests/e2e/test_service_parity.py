"""
The run loop moved into runtime.TradingService.run_cycle (phase 2 P1b). The
same scripted session driven through the old loop body and through the
service must place the same orders, exits and trades, and keep every invariant.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.e2e.conftest import Checked
from tests.e2e.harness import PriceFeed, StackConfig
from trading_ai.core.models import SignalDirection

LONG = SignalDirection.LONG


def _session(system: Checked) -> list[tuple[str, str, float]]:
    feed = PriceFeed(["AAPL", "MSFT"], seed=5)
    s = system.stack
    s.generators["AAPL"].push(LONG, stop_pct=0.02, reward_risk=2.0)
    s.cycle(feed)
    system.check()
    s.cycle(feed, moves={"AAPL": 0.06})          # take-profit exit
    s.generators["MSFT"].push(LONG, stop_pct=0.03)
    s.cycle(feed)
    s.transfer("deposit", 2_000)
    s.cycle(feed, moves={"MSFT": -0.05})         # stop-loss exit
    system.check()
    s.generators["AAPL"].push(LONG)
    s.generators["MSFT"].push(LONG)
    s.cycle(feed)
    system.kill()
    s.cycle(feed)
    system.check()
    s = system.restart()
    system.resume()
    s.generators["AAPL"].push(LONG)
    s.cycle(feed)
    system.check()
    orders = s.store.recent_orders(limit=100, book=s.book)
    return sorted((o["symbol"], o["side"], round(float(o["quantity"]), 2)) for o in orders)


def test_trading_service_matches_the_run_loop(tmp_path: Path) -> None:
    # Separate databases: funding transfers aren't per book, so two books in one
    # database would see each other's deposits.
    runs = []
    for name, cfg in (("loop", StackConfig(use_service=False)), ("service", StackConfig())):
        system = Checked(f"sqlite:///{tmp_path / name}.db", cfg)
        try:
            runs.append(_session(system))
        finally:
            system.stack.stop()
    loop, service = runs
    assert [(sym, side) for sym, side, _ in loop] == [(sym, side) for sym, side, _ in service]
    # Quantities follow equity, which differs only by random paper slippage.
    for (_, _, q1), (_, _, q2) in zip(loop, service, strict=True):
        assert q1 == pytest.approx(q2, rel=0.01)
    assert len(loop) >= 6
