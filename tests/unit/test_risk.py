"""
tests/unit/test_risk.py
========================
Unit tests for the risk management layer.

Tests verify:
  - Position sizing algorithms produce correct quantities
  - Kelly criterion behaves correctly at boundaries
  - RiskManager correctly approves / rejects signals
  - Emergency stop prevents new orders
  - Daily/weekly loss limits are enforced
"""

from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from tests.conftest import make_ohlcv


# ══════════════════════════════════════════════════════════════
#  Position Sizer
# ══════════════════════════════════════════════════════════════

class TestPositionSizer:
    def test_kelly_fraction_normal(self):
        from trading_ai.risk.position_sizer import kelly_fraction
        # 60% win rate, avg win = 2x avg loss → classic setup
        f = kelly_fraction(win_rate=0.60, avg_win=200, avg_loss=100, kelly_mult=0.25)
        assert 0 < f <= 0.05  # should be a small positive fraction (capped at 5%)

    def test_kelly_fraction_zero_loss(self):
        from trading_ai.risk.position_sizer import kelly_fraction
        # Edge case: zero avg_loss should return fallback
        f = kelly_fraction(win_rate=0.60, avg_win=200, avg_loss=0, kelly_mult=0.25)
        assert f == pytest.approx(0.01)

    def test_kelly_fraction_below_one_pct_win_rate(self):
        from trading_ai.risk.position_sizer import kelly_fraction
        f = kelly_fraction(win_rate=0.01, avg_win=100, avg_loss=100, kelly_mult=0.25)
        assert f == pytest.approx(0.001)

    def test_atr_position_size_proportional(self):
        """Larger ATR → smaller quantity (same risk budget), unless max_pct caps both."""
        from trading_ai.risk.position_sizer import atr_position_size
        q1, _ = atr_position_size(100_000, 100.0, atr_value=0.5,  risk_pct=0.005)
        q2, _ = atr_position_size(100_000, 100.0, atr_value=10.0, risk_pct=0.005)
        assert q1 > q2

    def test_atr_position_size_zero_price(self):
        from trading_ai.risk.position_sizer import atr_position_size
        q, s = atr_position_size(100_000, 0, atr_value=1.0)
        assert q == 0.0

    def test_fixed_fractional_basic(self):
        from trading_ai.risk.position_sizer import fixed_fractional
        qty = fixed_fractional(equity=100_000, price=100.0, fraction=0.02)
        assert qty == pytest.approx(20.0)

    def test_fixed_fractional_zero_price(self):
        from trading_ai.risk.position_sizer import fixed_fractional
        assert fixed_fractional(100_000, 0) == 0.0

    def test_position_sizer_atr_method(self):
        from trading_ai.risk.position_sizer import PositionSizer
        df     = make_ohlcv(100)
        sizer  = PositionSizer()
        result = sizer.calculate(equity=100_000, price=100.0, df=df, confidence=0.8)
        assert result["quantity"] > 0
        assert result["method"] in ("atr", "kelly", "fixed_fractional")
        assert result["fraction"] > 0

    def test_position_sizer_fallback_no_df(self):
        from trading_ai.risk.position_sizer import PositionSizer
        sizer  = PositionSizer()
        result = sizer.calculate(equity=100_000, price=100.0, confidence=0.5)
        assert result["method"] == "fixed_fractional"
        assert result["quantity"] > 0


# ══════════════════════════════════════════════════════════════
#  Risk Manager
# ══════════════════════════════════════════════════════════════

def _make_portfolio(equity: float = 100_000, daily_pnl: float = 0.0):
    from trading_ai.core.models import PortfolioSnapshot
    return PortfolioSnapshot(
        timestamp        = datetime.now(timezone.utc),
        cash             = equity,
        equity           = equity,
        positions        = (),
        open_orders      = (),
        total_pnl        = 0.0,
        daily_pnl        = daily_pnl,
        weekly_pnl       = daily_pnl,
        max_drawdown     = 0.0,
        current_drawdown = 0.0,
    )


def _make_signal(symbol: str = "AAPL", confidence: float = 0.7,
                 direction: str = "long", risk_reward: float = 2.0):
    from trading_ai.core.models import Signal, SignalDirection, MarketRegime
    return Signal(
        symbol      = symbol,
        direction   = SignalDirection.LONG if direction == "long" else SignalDirection.SHORT,
        confidence  = confidence,
        components  = (),
        regime      = MarketRegime.TRENDING_BULL,
        timestamp   = datetime.now(timezone.utc),
        entry_price = 150.0,
        risk_reward = risk_reward,
    )


class TestRiskManager:
    def test_approves_valid_signal(self, risk_manager):
        from trading_ai.risk.risk_manager import RiskCheckStatus
        signal    = _make_signal(confidence=0.7, risk_reward=2.0)
        portfolio = _make_portfolio(equity=100_000)
        result    = risk_manager.evaluate(signal, portfolio, price=150.0)
        assert result.approved
        assert result.order is not None

    def test_rejects_low_confidence(self, risk_manager):
        from trading_ai.risk.risk_manager import RiskCheckStatus
        signal    = _make_signal(confidence=0.10)   # below 0.30 threshold
        portfolio = _make_portfolio()
        result    = risk_manager.evaluate(signal, portfolio, price=150.0)
        assert not result.approved
        assert "confidence" in result.reason.lower()

    def test_rejects_on_daily_loss_limit(self, risk_params):
        from trading_ai.risk.risk_manager import RiskManager
        rm        = RiskManager(params=risk_params)
        # Simulate 2.5% daily loss (> 2% limit)
        portfolio = _make_portfolio(equity=100_000, daily_pnl=-2500.0)
        signal    = _make_signal(confidence=0.8)
        result    = rm.evaluate(signal, portfolio, price=150.0)
        assert not result.approved
        assert "daily" in result.reason.lower()

    def test_emergency_stop_blocks_all_orders(self, risk_manager):
        risk_manager.emergency_stop("test")
        signal    = _make_signal(confidence=0.99)
        portfolio = _make_portfolio()
        result    = risk_manager.evaluate(signal, portfolio)
        assert not result.approved
        assert "emergency" in result.reason.lower()
        risk_manager.clear_emergency_stop()

    def test_order_has_correct_side(self, risk_manager):
        from trading_ai.core.models import OrderSide
        signal    = _make_signal(direction="long")
        portfolio = _make_portfolio()
        result    = risk_manager.evaluate(signal, portfolio, price=150.0)
        if result.approved:
            assert result.order.side == OrderSide.BUY

    def test_order_quantity_positive(self, risk_manager):
        signal    = _make_signal(confidence=0.7)
        portfolio = _make_portfolio()
        result    = risk_manager.evaluate(signal, portfolio, price=150.0)
        if result.approved:
            assert result.order.quantity > 0

    def test_kelly_stats_initial(self, risk_manager):
        stats = risk_manager.kelly_stats
        assert "win_rate" in stats
        assert 0 <= stats["win_rate"] <= 1

    def test_record_trades_updates_stats(self, risk_manager):
        for _ in range(15):
            risk_manager.record_closed_trade(100.0)   # 15 wins
        for _ in range(5):
            risk_manager.record_closed_trade(-50.0)   # 5 losses
        stats = risk_manager.kelly_stats
        assert stats["win_rate"] > 0.5

    def test_risk_reward_filter(self, risk_params):
        from trading_ai.risk.risk_manager import RiskManager
        rm       = RiskManager(params=risk_params)
        signal   = _make_signal(confidence=0.8, risk_reward=0.5)  # below min 1.5
        portfolio = _make_portfolio()
        result   = rm.evaluate(signal, portfolio, price=150.0)
        assert not result.approved
        assert "risk" in result.reason.lower()

    def test_status_report_keys(self, risk_manager):
        status = risk_manager.status_report()
        expected_keys = {"emergency_stop", "daily_pnl", "weekly_pnl", "win_rate"}
        assert expected_keys.issubset(set(status.keys()))


# ══════════════════════════════════════════════════════════════
#  Paper Broker
# ══════════════════════════════════════════════════════════════

class TestPaperBroker:
    def test_buy_reduces_cash(self, paper_broker):
        from trading_ai.core.models import Order, OrderSide, OrderType
        initial_cash = paper_broker.get_account().cash
        order = Order(symbol="AAPL", side=OrderSide.BUY, quantity=10,
                      order_type=OrderType.MARKET)
        paper_broker.submit_order(order)
        assert paper_broker.get_account().cash < initial_cash

    def test_buy_creates_position(self, paper_broker):
        from trading_ai.core.models import Order, OrderSide, OrderType
        order = Order(symbol="AAPL", side=OrderSide.BUY, quantity=10,
                      order_type=OrderType.MARKET)
        paper_broker.submit_order(order)
        pos = paper_broker.get_position("AAPL")
        assert pos is not None
        assert pos.quantity == pytest.approx(10.0, abs=0.01)

    def test_sell_closes_position(self, paper_broker):
        from trading_ai.core.models import Order, OrderSide, OrderType
        paper_broker.submit_order(Order("AAPL", OrderSide.BUY, 10, OrderType.MARKET))
        paper_broker.submit_order(Order("AAPL", OrderSide.SELL, 10, OrderType.MARKET))
        pos = paper_broker.get_position("AAPL")
        assert pos is None

    def test_insufficient_capital_raises(self, paper_broker):
        from trading_ai.core.models import Order, OrderSide, OrderType
        from trading_ai.core.exceptions import InsufficientCapitalError
        giant_order = Order("AAPL", OrderSide.BUY, 100_000, OrderType.MARKET)
        with pytest.raises(InsufficientCapitalError):
            paper_broker.submit_order(giant_order)

    def test_equity_curve_grows_on_price_rise(self, paper_broker):
        from trading_ai.core.models import Order, OrderSide, OrderType
        paper_broker.submit_order(Order("AAPL", OrderSide.BUY, 100, OrderType.MARKET))
        eq_before = paper_broker.get_account().equity
        paper_broker.set_price("AAPL", 200.0)   # price doubled
        eq_after  = paper_broker.get_account().equity
        assert eq_after > eq_before
