"""Daily / weekly loss limits: they see intraday losses and reset on the engine clock."""

from __future__ import annotations

from datetime import UTC, datetime

import pandas as pd
import pytest

from trading_ai.core.models import (
    MarketRegime,
    Order,
    OrderSide,
    RiskParameters,
    Signal,
    SignalDirection,
    TimeFrame,
)
from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig
from trading_ai.risk.limits import TradingLimits
from trading_ai.sim import SimBroker, SimClock

MON = datetime(2024, 1, 8, 15, tzinfo=UTC)
BARS = pd.DataFrame({"close": [100.0]})


class _Gen:
    def __init__(self, symbol: str) -> None:
        self.symbol = symbol

    def generate(self, df_primary=None, **_):  # noqa: ANN001, ANN003, ANN201
        return Signal(symbol=self.symbol, direction=SignalDirection.LONG, confidence=0.9,
                      components=(), regime=MarketRegime.TRENDING_BULL,
                      timestamp=datetime.now(UTC), entry_price=100.0)


class Rig:
    """Holds 500 HELD at $100 ($50k of $100k); NEW is the symbol trying to enter."""

    def __init__(self, start: datetime = MON) -> None:
        self.clock = SimClock(start)
        self.broker = SimBroker(100_000, clock=self.clock.now)
        self.broker.connect()
        self.broker.set_price("HELD", 100.0)
        self.broker.set_price("NEW", 100.0)
        # The breaker (3% / 10%) is moved out of the way: these tests are about
        # RiskManager's own limits.
        self.engine = DecisionEngine(
            self.broker, {"NEW": _Gen("NEW")}, risk_params=RiskParameters(),  # type: ignore[dict-item]
            config=EngineConfig(primary_timeframe=TimeFrame.D1), clock=self.clock.now,
            limits=TradingLimits(daily_loss_limit_pct=0.5, max_drawdown_pct=0.5))
        self.engine.check_risk()
        self.broker.submit_order(Order(symbol="HELD", side=OrderSide.BUY, quantity=500))
        self.base = self.broker.get_account().equity
        self.engine.check_risk()

    def equity_change(self, pct: float) -> None:
        """Move HELD so equity is ``pct`` away from where the rig started."""
        self.broker.set_price("HELD", 100.0 + self.base * pct / 500)

    def at(self, *ymdh: int, pct: float | None = None) -> None:
        self.clock.set(datetime(*ymdh, tzinfo=UTC))  # type: ignore[misc, arg-type]
        if pct is not None:
            self.equity_change(pct)
        self.engine.check_risk()

    def skipped(self) -> str | None:
        return self.engine.decide("NEW", BARS).skipped


def test_loss_after_the_first_check_of_the_day_blocks_entries() -> None:
    rig = Rig()
    assert rig.skipped() is None                     # first check of the day: fine
    rig.equity_change(-0.025)
    assert "Daily loss" in (rig.skipped() or "")


def test_loss_just_under_the_daily_limit_still_trades() -> None:
    rig = Rig()
    assert rig.skipped() is None
    rig.equity_change(-0.018)
    assert rig.skipped() is None


def test_daily_block_lifts_the_next_day() -> None:
    rig = Rig()
    rig.at(2024, 1, 8, 20, pct=-0.025)
    assert "Daily loss" in (rig.skipped() or "")
    rig.at(2024, 1, 9, 15)
    assert rig.skipped() is None
    assert rig.engine.portfolio_snapshot().daily_pnl == pytest.approx(0.0)


def test_overnight_gap_counts_towards_the_new_day() -> None:
    rig = Rig()
    rig.at(2024, 1, 9, 15, pct=-0.025)               # first reading of Tuesday
    assert "Daily loss" in (rig.skipped() or "")


def test_weekly_limit_adds_up_small_days_and_resets_on_monday() -> None:
    rig = Rig()
    for day, pct in ((8, -0.015), (9, -0.03), (10, -0.045)):
        rig.at(2024, 1, day, 20, pct=pct)
        assert rig.skipped() is None, day            # each day is under 2%, the week under 5%
    rig.at(2024, 1, 11, 20, pct=-0.055)
    assert "Weekly loss" in (rig.skipped() or "")
    rig.at(2024, 1, 12, 20)
    assert "Weekly loss" in (rig.skipped() or "")    # still blocked on Friday
    rig.at(2024, 1, 15, 15)
    assert rig.skipped() is None


def test_week_does_not_reset_at_new_year() -> None:
    rig = Rig(datetime(2024, 12, 30, 15, tzinfo=UTC))   # Monday
    rig.at(2024, 12, 31, 20, pct=-0.018)
    rig.at(2025, 1, 2, 20, pct=-0.036)
    snap = rig.engine.portfolio_snapshot()
    assert snap.weekly_pnl == pytest.approx(-0.036 * rig.base, rel=1e-3)


def test_deposit_is_not_profit_on_the_day_or_after_the_roll() -> None:
    rig = Rig()
    rig.broker.adjust_cash(20_000)
    rig.engine.record_cash_flow(20_000)
    assert rig.engine.portfolio_snapshot().daily_pnl == pytest.approx(0.0, abs=100)
    # Settles before the first reading of the next day: the baseline moves too.
    rig.at(2024, 1, 8, 20)
    rig.clock.set(datetime(2024, 1, 9, 15, tzinfo=UTC))
    rig.broker.adjust_cash(-20_000)
    rig.engine.record_cash_flow(-20_000)
    assert rig.engine.portfolio_snapshot().daily_pnl == pytest.approx(0.0)


def test_failed_broker_read_never_becomes_the_baseline(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = Rig()
    rig.clock.set(datetime(2024, 1, 9, 15, tzinfo=UTC))
    with monkeypatch.context() as m:
        def down() -> None:
            raise ConnectionError("broker down")
        m.setattr(rig.broker, "get_account", down)
        rig.engine.portfolio_snapshot()
    rig.equity_change(-0.025)
    assert "Daily loss" in (rig.skipped() or "")


def test_status_shows_the_loss_without_waiting_for_a_signal() -> None:
    rig = Rig()
    rig.equity_change(-0.01)
    st = rig.engine.status()
    assert st["risk_status"]["daily_pnl"] == st["daily_pnl"] == pytest.approx(-0.01 * rig.base)
