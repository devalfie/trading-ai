"""Daily / weekly loss limits: they see intraday losses and reset on the engine clock."""

from __future__ import annotations

from datetime import UTC, datetime

import pandas as pd
import pytest
from sqlalchemy import create_engine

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
from trading_ai.risk import policy
from trading_ai.risk.limits import TradingLimits
from trading_ai.sim import SimBroker, SimClock
from trading_ai.storage.engine_state import EngineStateStore

MON = datetime(2024, 1, 8, 15, tzinfo=UTC)
BARS = pd.DataFrame({"close": [100.0], "volume": [1e6]})


class _Gen:
    def __init__(self, symbol: str) -> None:
        self.symbol = symbol

    def generate(self, df_primary=None, **_):  # noqa: ANN001, ANN003, ANN201
        return Signal(symbol=self.symbol, direction=SignalDirection.LONG, confidence=0.9,
                      components=(), regime=MarketRegime.TRENDING_BULL,
                      timestamp=datetime.now(UTC), entry_price=100.0)


@pytest.fixture(autouse=True)
def _no_sector_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    The rig holds half the account in one unmapped name, and moves the breaker
    out of the way; only the loss limits are under test.
    """
    monkeypatch.setattr(policy, "MAX_SECTOR_WEIGHT", 1.0)
    monkeypatch.setattr(policy, "MAX_BREAKER_DAILY_LOSS", 1.0)
    monkeypatch.setattr(policy, "MAX_DRAWDOWN", 1.0)


class Rig:
    """Holds 500 HELD at $100 ($50k of $100k); NEW is the symbol trying to enter."""

    def __init__(self, start: datetime = MON) -> None:
        self.db = create_engine("sqlite://")
        self.clock = SimClock(start)
        self.broker = SimBroker(100_000, clock=self.clock.now)
        self.broker.connect()
        self.broker.set_price("HELD", 100.0)
        self.broker.set_price("NEW", 100.0)
        self.start_engine()
        self.engine.check_risk()
        self.broker.submit_order(Order(symbol="HELD", side=OrderSide.BUY, quantity=500))
        self.base = self.broker.get_account().equity
        self.engine.check_risk()

    def start_engine(self) -> None:
        """A fresh engine on the same broker and database: what a restart does."""
        # The breaker (3% / 10%) is moved out of the way: these tests are about
        # RiskManager's own limits.
        self.engine = DecisionEngine(
            self.broker, {"NEW": _Gen("NEW")}, risk_params=RiskParameters(),  # type: ignore[dict-item]
            config=EngineConfig(primary_timeframe=TimeFrame.D1), clock=self.clock.now,
            limits=TradingLimits(daily_loss_limit_pct=0.5, max_drawdown_pct=0.5))
        self.engine.attach_state_store(EngineStateStore(self.db, "paper:t"))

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


# ── restarts ────────────────────────────────────────────────

def test_restart_keeps_the_days_loss() -> None:
    rig = Rig()
    rig.at(2024, 1, 8, 20, pct=-0.025)
    rig.start_engine()
    assert "Daily loss" in (rig.skipped() or "")
    rig.at(2024, 1, 9, 15)
    assert rig.skipped() is None                     # and it still lifts the next day


def test_restart_keeps_the_weeks_loss() -> None:
    rig = Rig()
    for day, pct in ((8, -0.018), (9, -0.036), (10, -0.054)):
        rig.at(2024, 1, day, 20, pct=pct)
    rig.clock.set(datetime(2024, 1, 11, 15, tzinfo=UTC))
    rig.start_engine()
    assert "Weekly loss" in (rig.skipped() or "")
    rig.clock.set(datetime(2024, 1, 15, 15, tzinfo=UTC))
    rig.start_engine()
    assert rig.skipped() is None


def test_loss_while_the_app_was_down_overnight_counts() -> None:
    rig = Rig()
    rig.clock.set(datetime(2024, 1, 9, 15, tzinfo=UTC))
    rig.equity_change(-0.025)
    rig.start_engine()
    assert "Daily loss" in (rig.skipped() or "")


def test_withdrawal_then_restart_is_not_a_loss() -> None:
    rig = Rig()
    rig.broker.adjust_cash(-20_000)
    rig.engine.record_cash_flow(-20_000)             # restart before the next cycle
    rig.start_engine()
    assert rig.engine.portfolio_snapshot().daily_pnl == pytest.approx(0.0, abs=100)


def test_each_book_has_its_own_loss_count() -> None:
    rig = Rig()
    rig.at(2024, 1, 8, 20, pct=-0.025)
    assert EngineStateStore(rig.db, "paper:other").load_baselines() is None


def test_failed_saves_never_stop_the_limits_but_a_failed_read_stops_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_: object) -> None:
        raise OSError("disk full")
    rig = Rig()
    monkeypatch.setattr(EngineStateStore, "save_baselines", broken)
    monkeypatch.setattr(EngineStateStore, "load_baselines", broken)
    rig.at(2024, 1, 8, 20, pct=-0.025)
    assert "Daily loss" in (rig.skipped() or "")
    with pytest.raises(OSError, match="disk full"):  # not "starts, counting from now"
        rig.start_engine()


def test_unchanged_baselines_are_not_rewritten(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = Rig()
    writes: list[object] = []
    monkeypatch.setattr(EngineStateStore, "save_baselines", lambda _s, v: writes.append(v))
    for _ in range(3):
        rig.engine.check_risk()
    assert writes == []


# ── resume after a drawdown ─────────────────────────────────

def _drawdown_stop(rig: Rig) -> None:
    """Lose 11% over three weeks, so only the 10% drawdown limit is in play."""
    for day, pct in ((8, -0.0), (9, -0.018), (16, -0.036), (17, -0.054), (23, -0.072),
                     (24, -0.09), (30, -0.11)):
        rig.at(2024, 1, day, 20, pct=pct)
    rig.at(2024, 2, 5, 15)
    assert "Drawdown limit" in (rig.skipped() or "") and rig.engine.risk_halted


def test_resume_accepts_the_drawdown_and_trades_again() -> None:
    rig = Rig()
    _drawdown_stop(rig)
    old_peak, equity = 100_000, rig.broker.get_account().equity
    note = rig.engine.resume()
    assert note == (f"drawdown stop re-based at ${equity:,.2f} on resume "
                    f"(old peak ${old_peak:,.2f})")
    assert rig.engine.activity.recent(1)[0].message == f"Trading resumed; {note}"
    assert rig.skipped() is None and not rig.engine.risk_halted


def test_after_resume_a_further_10pct_drawdown_stops_again() -> None:
    rig = Rig()
    _drawdown_stop(rig)
    rig.engine.resume()
    rig.at(2024, 2, 12, 15, pct=-0.1995)             # 10% below Resume, just above the floor
    rig.at(2024, 2, 19, 15)                          # past the daily and weekly limits
    assert "Drawdown limit" in (rig.skipped() or "") and rig.engine.risk_halted


def test_resume_does_not_clear_the_daily_or_weekly_loss() -> None:
    rig = Rig()
    rig.at(2024, 1, 8, 20, pct=-0.025)
    rig.engine.resume()
    assert "Daily loss" in (rig.skipped() or "")
    rig = Rig()
    for day, pct in ((8, -0.018), (9, -0.036), (10, -0.054), (11, -0.054)):
        rig.at(2024, 1, day, 20, pct=pct)
    rig.engine.resume()
    assert "Weekly loss" in (rig.skipped() or "")


def test_resume_below_the_drawdown_limit_keeps_the_peak() -> None:
    rig = Rig()
    rig.at(2024, 1, 9, 20, pct=-0.06)
    rig.engine.pause("manual")
    assert rig.engine.resume() is None
    assert rig.engine.activity.recent(1)[0].message == "Trading resumed"
    assert rig.engine.portfolio_snapshot().current_drawdown == pytest.approx(0.06, abs=1e-3)


# ── the 20% floor under Resume ──────────────────────────────

def _past_floor(rig: Rig) -> None:
    """Stop at 10%, Resume, then keep losing to 21% below the high."""
    _drawdown_stop(rig)
    rig.engine.resume()
    rig.at(2024, 2, 12, 20, pct=-0.155)
    rig.at(2024, 2, 19, 20, pct=-0.21)
    rig.at(2024, 2, 26, 15)


def test_resume_never_restarts_trading_past_20pct_below_the_high() -> None:
    rig = Rig()
    _past_floor(rig)
    for _ in range(3):
        note = rig.engine.resume()
        assert note and "floor" in note
        assert rig.engine.risk_halted
        assert rig.engine.activity.recent(1)[0].level == "critical"
        assert "Emergency stop" in (rig.skipped() or "")


def test_the_floor_blocks_entries_without_a_resume() -> None:
    rig = Rig()
    rig.at(2024, 1, 9, 20, pct=-0.09)
    rig.at(2024, 1, 16, 20, pct=-0.21)
    rig.at(2024, 1, 23, 15)
    assert "floor" in (rig.skipped() or "")


def test_a_restart_resets_neither_the_high_nor_the_resume() -> None:
    rig = Rig()
    _drawdown_stop(rig)
    rig.engine.resume()
    rig.start_engine()
    assert rig.skipped() is None                     # the re-based peak survived
    rig.at(2024, 2, 12, 20, pct=-0.21)
    rig.at(2024, 2, 19, 15)
    rig.start_engine()
    rig.engine.resume()
    assert "Emergency stop" in (rig.skipped() or "")   # and so did the high


def test_withdrawals_do_not_count_towards_the_floor() -> None:
    rig = Rig()
    rig.broker.adjust_cash(-40_000)
    rig.engine.record_cash_flow(-40_000)
    assert rig.engine.portfolio_snapshot().drawdown_from_high == pytest.approx(0.0, abs=0.01)


def test_the_high_comes_from_the_account_not_the_configured_capital() -> None:
    broker = SimBroker(10_000)                       # engine still assumes $100,000
    broker.connect()
    eng = DecisionEngine(broker, {}, initial_capital=100_000)
    assert eng.portfolio_snapshot().drawdown_from_high == 0.0
