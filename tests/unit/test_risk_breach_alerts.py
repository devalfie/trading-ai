"""The phone alert says what a risk limit did, and says it once."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from trading_ai.core.events import EventBus, RiskBreachEvent
from trading_ai.core.models import (
    MarketRegime,
    PortfolioSnapshot,
    Signal,
    SignalDirection,
)
from trading_ai.risk.risk_manager import RiskManager

NOW = datetime(2026, 12, 23, 15, 0, tzinfo=UTC)


def snapshot(at: datetime = NOW, **kw: float) -> PortfolioSnapshot:
    values = {"daily_pnl": 0.0, "weekly_pnl": 0.0, "current_drawdown": 0.0} | kw
    return PortfolioSnapshot(timestamp=at, cash=90_000.0, equity=90_000.0, positions=(),
                             open_orders=(), total_pnl=0.0, max_drawdown=0.0,
                             drawdown_from_high=0.0, **values)


def setup() -> tuple[RiskManager, list[str], Signal]:
    bus, seen = EventBus(), []
    bus.register(RiskBreachEvent, lambda e: seen.append(e.message))
    signal = Signal(symbol="AAPL", direction=SignalDirection.LONG, confidence=0.8,
                    components=(), regime=MarketRegime.UNKNOWN, timestamp=NOW,
                    risk_reward=2.0, stop_loss=97.0, take_profit=106.0, entry_price=100.0)
    return RiskManager(event_bus=bus), seen, signal


def test_weekly_limit_alerts_once_a_day_not_once_a_signal() -> None:
    risk, seen, signal = setup()
    for _ in range(5):
        risk.evaluate(signal, snapshot(weekly_pnl=-6_000.0), None, price=100.0)
    assert len(seen) == 1
    assert "no new buys until next week" in seen[0]
    risk.evaluate(signal, snapshot(NOW + timedelta(days=1), weekly_pnl=-6_000.0),
                  None, price=100.0)
    assert len(seen) == 2      # still reminded on a new day


def test_drawdown_halt_says_buying_is_stopped_until_resume() -> None:
    risk, seen, signal = setup()
    risk.evaluate(signal, snapshot(current_drawdown=0.11), None, price=100.0)
    assert "new buys are stopped until you press Resume" in seen[0]
    risk.clear_emergency_stop()      # Resume, then the limit is hit again
    risk.evaluate(signal, snapshot(current_drawdown=0.11), None, price=100.0)
    assert len(seen) == 2
