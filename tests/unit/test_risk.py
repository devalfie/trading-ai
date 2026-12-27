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

from datetime import UTC, datetime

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
        timestamp        = datetime.now(UTC),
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
    from trading_ai.core.models import MarketRegime, Signal, SignalDirection
    return Signal(
        symbol      = symbol,
        direction   = SignalDirection.LONG if direction == "long" else SignalDirection.SHORT,
        confidence  = confidence,
        components  = (),
        regime      = MarketRegime.TRENDING_BULL,
        timestamp   = datetime.now(UTC),
        entry_price = 150.0,
        risk_reward = risk_reward,
    )


def _bars():
    """One day of liquid trading: the risk manager refuses unknown liquidity."""
    import pandas as pd
    return pd.DataFrame({"close": [150.0], "volume": [1e6]})


class TestRiskManager:
    def test_approves_valid_signal(self, risk_manager):
        signal    = _make_signal(confidence=0.7, risk_reward=2.0)
        portfolio = _make_portfolio(equity=100_000)
        result    = risk_manager.evaluate(signal, portfolio, market_data=_bars(), price=150.0)
        assert result.approved
        assert result.order is not None

    def test_rejects_low_confidence(self, risk_manager):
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

    @pytest.mark.parametrize("stop_atr, target_atr", [(2.0, 3.0), (1.5, 2.25), (3.0, 4.5)])
    def test_reward_risk_at_the_minimum_does_not_depend_on_rounding(
            self, risk_manager, stop_atr, target_atr):
        # For some ATR values the ratio of the two distances is 1.4999999999999998.
        ratios = [(a * target_atr) / (a * stop_atr) for a in (x / 997 for x in range(1, 5000))]
        worst = min(ratios)
        assert worst < 1.5
        signal = _make_signal(confidence=0.8, risk_reward=worst)
        decision = risk_manager.evaluate(signal, _make_portfolio(), _bars(), price=150.0)
        assert not (decision.reason or "").startswith("Risk/reward")

    @pytest.mark.parametrize("ratio", [1.49, 1.499999])
    def test_reward_risk_below_the_minimum_is_still_refused(self, risk_manager, ratio):
        signal = _make_signal(confidence=0.8, risk_reward=ratio)
        decision = risk_manager.evaluate(signal, _make_portfolio(), _bars(), price=150.0)
        assert not decision.approved
        assert decision.reason.startswith("Risk/reward")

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
        from trading_ai.core.exceptions import InsufficientCapitalError
        from trading_ai.core.models import Order, OrderSide, OrderType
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


# ── the risk envelope (docs/autonomous-appliance-spec.md 4.1) ──

def _snapshot(equity: float = 100_000.0, positions=(), open_orders=()):
    from dataclasses import replace
    return replace(_make_portfolio(equity=equity), positions=tuple(positions),
                   open_orders=tuple(open_orders))


def _position(symbol: str, value: float, price: float = 100.0, stop: float | None = None):
    from trading_ai.core.models import OrderSide, Position
    return Position(symbol=symbol, side=OrderSide.BUY, quantity=value / price,
                    avg_entry_price=price, last_price=price, stop_loss=stop)


def _buy(symbol: str = "AAPL", stop: float | None = 95.0, *, positions=(), open_orders=(),
         volume: float = 1e7, **manager):
    """Ask for a $100 long with the most permissive settings the envelope allows."""
    from dataclasses import replace

    import pandas as pd

    from trading_ai.core.models import RiskParameters
    from trading_ai.risk.risk_manager import RiskManager

    greedy = RiskParameters(max_position_size_pct=1.0, max_portfolio_exposure=5.0,
                            max_daily_loss_pct=1.0, max_weekly_loss_pct=1.0)
    risk = RiskManager(params=greedy, **manager)
    signal = replace(_make_signal(symbol, confidence=1.0), entry_price=100.0, stop_loss=stop)
    bars = pd.DataFrame({"close": [100.0], "volume": [volume]})
    return risk.evaluate(signal, _snapshot(positions=positions, open_orders=open_orders),
                         market_data=bars)


def test_greedy_settings_are_clamped() -> None:
    from trading_ai.core.models import RiskParameters
    from trading_ai.risk import policy
    from trading_ai.risk.limits import TradingLimits
    from trading_ai.risk.risk_manager import RiskManager

    params = RiskManager(params=RiskParameters(
        max_daily_loss_pct=0.5, max_weekly_loss_pct=0.5, max_position_size_pct=0.9,
        max_portfolio_exposure=3.0)).params
    assert (params.max_daily_loss_pct, params.max_weekly_loss_pct,
            params.max_position_size_pct, params.max_portfolio_exposure) == (0.02, 0.05, 0.10, 1.0)
    limits = TradingLimits.from_env({"TRADING_LIMIT_MAX_DRAWDOWN_PCT": "0.5",
                                     "TRADING_LIMIT_DAILY_LOSS_LIMIT_PCT": "0.2",
                                     "TRADING_LIMIT_MAX_GROSS_EXPOSURE": "4"})
    assert limits.max_drawdown_pct == policy.MAX_DRAWDOWN
    assert limits.daily_loss_limit_pct == policy.MAX_BREAKER_DAILY_LOSS
    assert limits.max_gross_exposure == 1.0


@pytest.mark.parametrize("bad", ["nan", "inf"])
def test_non_numbers_cannot_switch_a_limit_off(bad: str) -> None:
    from trading_ai.risk.limits import TradingLimits

    with pytest.raises(ValueError):
        TradingLimits.from_env({"TRADING_LIMIT_MAX_DRAWDOWN_PCT": bad})


def test_stock_and_etf_weight_ceilings() -> None:
    # With no price history for ATR, sizing uses half the cap: 10% -> $5,000.
    assert _buy("AAPL", stop=99.0).order.quantity * 100 == pytest.approx(5_000)
    # An ETF gets no more than a stock unless asked for, and never over 30%.
    assert _buy("SPY", stop=99.0).order.quantity * 100 == pytest.approx(5_000)
    wide = _buy("SPY", stop=99.0, max_etf_position_pct=0.9)
    assert wide.order.quantity * 100 == pytest.approx(15_000)
    # A holding already at the ceiling leaves no room to add.
    full = _buy("AAPL", stop=99.0, positions=[_position("AAPL", 10_000, stop=99.0)])
    assert not full.approved and "position weight" in full.reason


def test_loss_at_stop_is_at_most_one_percent() -> None:
    order = _buy(stop=60.0).order
    assert order.quantity * 40 <= 1_000.0 + 1e-6


def test_portfolio_heat_is_at_most_six_percent() -> None:
    held = [_position(f"S{i}", 11_000, stop=50.0) for i in range(1)]   # $5,500 at risk
    order = _buy("SPY", stop=90.0, positions=held).order
    assert 5_500 + order.quantity * 10 <= 6_000 + 1e-6
    full = _buy("SPY", stop=90.0, positions=[_position("S0", 12_000, stop=50.0)])
    assert not full.approved and "portfolio heat" in full.reason


def test_unknown_stops_count_towards_heat() -> None:
    result = _buy("SPY", positions=[_position("AAPL", 60_000)])   # assumed 10% away = 6%
    assert not result.approved and "portfolio heat" in result.reason


def test_order_is_at_most_one_percent_of_daily_volume() -> None:
    order = _buy(volume=2_000.0).order                            # $200k a day
    assert order.quantity * 100 == pytest.approx(2_000)


def test_no_price_history_means_no_entry() -> None:
    from trading_ai.risk.risk_manager import RiskManager

    result = RiskManager().evaluate(_make_signal(), _snapshot(), price=150.0)
    assert not result.approved and "Liquidity unknown" in result.reason


def test_sector_ceiling_counts_held_names() -> None:
    held = [_position("MSFT", 25_000, stop=99.0)]
    order = _buy("AAPL", stop=99.0, positions=held).order
    assert order.quantity * 100 == pytest.approx(5_000)           # 30% technology
    unmapped = [_position("ZZZA", 30_000, stop=99.0)]
    assert not _buy("ZZZB", stop=99.0, positions=unmapped).approved


def test_orders_waiting_to_fill_count() -> None:
    from trading_ai.core.models import Order, OrderSide

    waiting = Order(symbol="MSFT", side=OrderSide.BUY, quantity=250, limit_price=100.0)
    order = _buy("AAPL", stop=99.0, open_orders=[waiting]).order
    assert order.quantity * 100 == pytest.approx(5_000)


def test_t_bills_are_cash() -> None:
    bills = [_position("SGOV", 80_000)]
    assert _buy("AAPL", stop=99.0, positions=bills).approved


def test_close_signal_never_opens_a_position() -> None:
    from dataclasses import replace

    from trading_ai.core.models import OrderSide, SignalDirection
    from trading_ai.risk.risk_manager import RiskManager

    close = replace(_make_signal(), direction=SignalDirection.CLOSE)
    assert not RiskManager().evaluate(close, _snapshot()).approved
    held = _snapshot(positions=[_position("AAPL", 1_234)])
    order = RiskManager().evaluate(close, held).order
    assert order is not None
    assert (order.side, order.quantity) == (OrderSide.SELL, pytest.approx(12.34))


def test_gate_refuses_what_the_envelope_forbids() -> None:
    from trading_ai.core.models import Order, OrderSide
    from trading_ai.risk.limits import PreTradeGate, TradingLimits

    gate = PreTradeGate(TradingLimits(max_order_value=50_000.0))

    def check(symbol: str, qty: float, stop: float | None = 99.0, positions=()) -> str:
        order = Order(symbol=symbol, side=OrderSide.BUY, quantity=qty, stop_loss=stop)
        return gate.check(order, 100.0, _snapshot(positions=positions)).check

    assert check("AAPL", 101) == "max_position_weight"
    assert check("SPY", 200) == "ok"
    assert check("SPY", 301) == "max_position_weight"
    assert check("AAPL", 100, stop=80.0) == "max_loss_at_stop"
    assert check("AAPL", 100, positions=[_position("MSFT", 25_000)]) == "max_sector_weight"
    assert check("SGOV", 250, stop=None) == "ok"
    assert check("AAPL", 50, positions=[_position("SGOV", 98_000)]) == "max_gross_exposure"
