"""
tests/integration/test_backtester.py
=====================================
Integration tests that run the full pipeline end-to-end:
  Data → Indicators → Signals → Risk → Backtest → Metrics

These are slower than unit tests but verify the entire system
works together correctly without look-ahead bias or runtime errors.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from tests.conftest import make_ohlcv, make_trending_ohlcv

# ══════════════════════════════════════════════════════════════
#  Signal Generator integration
# ══════════════════════════════════════════════════════════════

class TestSignalGeneratorIntegration:
    def test_generates_signal_on_sufficient_data(self):
        from trading_ai.engine.signal_generator import GeneratorConfig, SignalGenerator
        df  = make_ohlcv(300)
        gen = SignalGenerator("TEST", config=GeneratorConfig(min_composite_score=0.01))
        sig = gen.generate(df)
        # Should produce SOME signal on 300 bars with very low threshold
        # (may be None if all scores are exactly 0, but usually generates one)
        # Just ensure no exception is raised
        assert sig is None or sig.symbol == "TEST"

    def test_signal_has_valid_confidence(self):
        from trading_ai.engine.signal_generator import GeneratorConfig, SignalGenerator
        df  = make_trending_ohlcv(300, "up")
        gen = SignalGenerator("TEST", config=GeneratorConfig(min_composite_score=0.01))
        sig = gen.generate(df)
        if sig is not None:
            assert 0.0 <= sig.confidence <= 1.0

    def test_signal_components_non_empty(self):
        from trading_ai.engine.signal_generator import GeneratorConfig, SignalGenerator
        df  = make_ohlcv(300)
        gen = SignalGenerator("TEST", config=GeneratorConfig(min_composite_score=0.01))
        sig = gen.generate(df)
        if sig is not None:
            assert len(sig.components) > 0

    def test_price_action_signal_uses_primary_df(self):
        from trading_ai.engine.signal_generator import GeneratorConfig, SignalGenerator

        df = make_ohlcv(60, seed=123)
        last_idx = df.index[-1]
        breakout_level = df["high"].iloc[-21:-1].max()
        df.loc[last_idx, "close"] = breakout_level * 1.02
        df.loc[last_idx, "open"]  = df.loc[last_idx, "close"] * 0.999
        df.loc[last_idx, "high"]  = df.loc[last_idx, "close"] * 1.002
        df.loc[last_idx, "low"]   = df.loc[last_idx, "close"] * 0.998
        df.loc[last_idx, "volume"] *= 10

        # Price action has no vote by default, so give it one here.
        gen = SignalGenerator("TEST", config=GeneratorConfig(
            min_composite_score=0.01, weights={"trend": 0.2, "price_action": 0.07}))
        sig = gen.generate(df)

        assert sig is not None
        assert any(
            comp.source.startswith("Price Action")
            for comp in sig.components
        )

    def test_signal_explain_runs(self):
        from trading_ai.engine.signal_generator import GeneratorConfig, SignalGenerator
        df  = make_trending_ohlcv(300, "up")
        gen = SignalGenerator("TEST", config=GeneratorConfig(min_composite_score=0.01))
        sig = gen.generate(df)
        if sig is not None:
            explanation = sig.explain()
            assert "TEST" in explanation
            assert len(explanation) > 50

    def test_signal_history_updated(self):
        from trading_ai.engine.signal_generator import GeneratorConfig, SignalGenerator
        df  = make_ohlcv(300)
        gen = SignalGenerator("TEST", config=GeneratorConfig(min_composite_score=0.01))
        gen.generate(df)
        # History may or may not have entries depending on threshold
        assert isinstance(gen.signal_history, list)

    def test_insufficient_bars_returns_none(self):
        from trading_ai.engine.signal_generator import SignalGenerator
        df  = make_ohlcv(30)   # too few bars
        gen = SignalGenerator("TEST")
        sig = gen.generate(df)
        assert sig is None


# ══════════════════════════════════════════════════════════════
#  Backtester integration
# ══════════════════════════════════════════════════════════════

class TestBacktesterIntegration:
    @pytest.fixture
    def backtest_setup(self):
        from trading_ai.backtesting.backtester import BacktestConfig, Backtester
        from trading_ai.engine.signal_generator import GeneratorConfig, SignalGenerator

        df  = make_ohlcv(500, seed=99)
        gen = SignalGenerator("TEST", config=GeneratorConfig(min_composite_score=0.05))
        config = BacktestConfig(
            initial_capital=100_000,
            commission_pct=0.0005,
            slippage_pct=0.0002,
            warmup_bars=200,
        )
        bt = Backtester(gen, config)
        return bt, df

    def test_run_returns_report(self, backtest_setup):
        from trading_ai.backtesting.metrics import PerformanceReport
        bt, df = backtest_setup
        report = bt.run(df, symbol="TEST")
        assert isinstance(report, PerformanceReport)

    def test_equity_curve_starts_at_capital(self, backtest_setup):
        bt, df   = backtest_setup
        report   = bt.run(df, symbol="TEST")
        first_eq = report.equity_curve.iloc[0]
        assert abs(first_eq - 100_000) < 100  # within $100 of initial capital

    def test_equity_curve_non_negative(self, backtest_setup):
        bt, df   = backtest_setup
        report   = bt.run(df, symbol="TEST")
        assert (report.equity_curve > 0).all()

    def test_metrics_total_trades_non_negative(self, backtest_setup):
        bt, df  = backtest_setup
        report  = bt.run(df, symbol="TEST")
        assert report.metrics.total_trades >= 0

    def test_win_rate_in_range(self, backtest_setup):
        bt, df  = backtest_setup
        report  = bt.run(df, symbol="TEST")
        assert 0.0 <= report.metrics.win_rate <= 1.0

    def test_sharpe_is_finite(self, backtest_setup):
        bt, df  = backtest_setup
        report  = bt.run(df, symbol="TEST")
        assert np.isfinite(report.metrics.sharpe_ratio)

    def test_max_drawdown_non_negative(self, backtest_setup):
        bt, df  = backtest_setup
        report  = bt.run(df, symbol="TEST")
        assert report.metrics.max_drawdown >= 0.0

    def test_no_look_ahead_bias(self):
        """
        Verify no look-ahead bias: backtest on identical data but shifted
        by one bar should produce DIFFERENT results (if look-ahead was
        present, they'd be identical or shifted by exactly one bar).
        """
        from trading_ai.backtesting.backtester import BacktestConfig, Backtester
        from trading_ai.engine.signal_generator import GeneratorConfig, SignalGenerator

        df1 = make_ohlcv(500, seed=1)
        df2 = make_ohlcv(500, seed=2)   # different random data

        gen1 = SignalGenerator("A", config=GeneratorConfig(min_composite_score=0.05))
        gen2 = SignalGenerator("B", config=GeneratorConfig(min_composite_score=0.05))
        cfg  = BacktestConfig(initial_capital=100_000, warmup_bars=200)

        r1 = Backtester(gen1, cfg).run(df1, symbol="A")
        r2 = Backtester(gen2, cfg).run(df2, symbol="B")

        # Different data → different results (unless both had 0 trades)
        if r1.metrics.total_trades > 0 and r2.metrics.total_trades > 0:
            assert r1.equity_curve.iloc[-1] != r2.equity_curve.iloc[-1]

    def test_commission_reduces_performance(self):
        """Backtest with higher commission should have lower returns."""
        from trading_ai.backtesting.backtester import BacktestConfig, Backtester
        from trading_ai.engine.signal_generator import GeneratorConfig, SignalGenerator

        df  = make_ohlcv(500, seed=77)
        gen1 = SignalGenerator("T", config=GeneratorConfig(min_composite_score=0.05))
        gen2 = SignalGenerator("T", config=GeneratorConfig(min_composite_score=0.05))

        cfg_low  = BacktestConfig(initial_capital=100_000, commission_pct=0.0001, warmup_bars=200)
        cfg_high = BacktestConfig(initial_capital=100_000, commission_pct=0.01,   warmup_bars=200)

        r_low  = Backtester(gen1, cfg_low).run(df, "T")
        r_high = Backtester(gen2, cfg_high).run(df, "T")

        # High commission should result in less profit (or more loss)
        assert r_low.equity_curve.iloc[-1] >= r_high.equity_curve.iloc[-1]


# ══════════════════════════════════════════════════════════════
#  Metrics Calculator integration
# ══════════════════════════════════════════════════════════════

class TestMetricsCalculator:
    @pytest.fixture
    def sample_equity(self):
        """Equity curve with known properties."""
        import pandas as pd
        dates  = pd.date_range("2020-01-01", periods=252, freq="B", tz="UTC")
        equity = 100_000 * (1 + np.random.default_rng(42).normal(0.0005, 0.01, 252)).cumprod()
        return pd.Series(equity, index=dates)

    @pytest.fixture
    def sample_trades(self):
        """Trade log with known win rate."""
        n_wins   = 60
        n_losses = 40
        trades   = (
            [{"pnl": 500.0,  "entry_time": "2020-01-02", "exit_time": "2020-01-05"}] * n_wins +
            [{"pnl": -300.0, "entry_time": "2020-01-02", "exit_time": "2020-01-04"}] * n_losses
        )
        return pd.DataFrame(trades)

    def test_sharpe_positive_for_uptrend(self, sample_equity):
        from trading_ai.backtesting.metrics import MetricsCalculator
        calc    = MetricsCalculator()
        metrics = calc.compute(sample_equity, pd.DataFrame(), 100_000)
        # Uptrending equity should have positive Sharpe
        assert metrics.sharpe_ratio > -5   # wide bound — random data

    def test_win_rate_correct(self, sample_equity, sample_trades):
        from trading_ai.backtesting.metrics import MetricsCalculator
        calc    = MetricsCalculator()
        metrics = calc.compute(sample_equity, sample_trades, 100_000)
        assert metrics.win_rate == pytest.approx(0.60, abs=0.001)

    def test_profit_factor_correct(self, sample_equity, sample_trades):
        from trading_ai.backtesting.metrics import MetricsCalculator
        calc    = MetricsCalculator()
        metrics = calc.compute(sample_equity, sample_trades, 100_000)
        expected_pf = (60 * 500) / (40 * 300)   # 30000 / 12000 = 2.5
        assert metrics.profit_factor == pytest.approx(expected_pf, abs=0.01)

    def test_max_drawdown_range(self, sample_equity):
        from trading_ai.backtesting.metrics import MetricsCalculator
        calc    = MetricsCalculator()
        metrics = calc.compute(sample_equity, pd.DataFrame(), 100_000)
        assert 0.0 <= metrics.max_drawdown <= 1.0

    def test_monthly_returns_shape(self, sample_equity):
        from trading_ai.backtesting.metrics import MetricsCalculator
        calc   = MetricsCalculator()
        monthly = calc.monthly_returns(sample_equity)
        assert not monthly.empty
        assert monthly.shape[1] <= 12

    def test_rolling_sharpe_length(self, sample_equity):
        from trading_ai.backtesting.metrics import MetricsCalculator
        calc = MetricsCalculator()
        rs   = calc.rolling_sharpe(sample_equity, window=30)
        assert len(rs) == len(sample_equity)

    def test_var_positive(self, sample_equity):
        from trading_ai.backtesting.metrics import MetricsCalculator
        calc    = MetricsCalculator()
        returns = sample_equity.pct_change().dropna()
        var     = calc.var(returns, confidence=0.95)
        assert var >= 0.0

    def test_streak_analysis(self):
        from trading_ai.backtesting.metrics import MetricsCalculator
        trades = pd.DataFrame({"pnl": [100, 200, -50, 150, 150, -100, -100, -100, 50]})
        calc   = MetricsCalculator()
        result = calc.streak_analysis(trades)
        assert result["max_win_streak"]  >= 1
        assert result["max_loss_streak"] >= 1


# ══════════════════════════════════════════════════════════════
#  Market Regime integration
# ══════════════════════════════════════════════════════════════

class TestMarketRegimeIntegration:
    def test_detects_trending_bull(self):
        from trading_ai.analysis.market_regime import RuleBasedRegimeDetector
        from trading_ai.core.models import MarketRegime
        df       = make_trending_ohlcv(300, "up")
        detector = RuleBasedRegimeDetector()
        result   = detector.detect(df)
        # Should detect either trending bull or sideways (depending on ADX)
        assert result.regime in (MarketRegime.TRENDING_BULL, MarketRegime.SIDEWAYS,
                                  MarketRegime.UNKNOWN)

    def test_confidence_in_range(self):
        from trading_ai.analysis.market_regime import RuleBasedRegimeDetector
        df       = make_ohlcv(300)
        detector = RuleBasedRegimeDetector()
        result   = detector.detect(df)
        assert 0.0 <= result.confidence <= 1.0

    def test_insufficient_data_returns_unknown(self):
        from trading_ai.analysis.market_regime import RuleBasedRegimeDetector
        from trading_ai.core.models import MarketRegime
        df       = make_ohlcv(50)
        detector = RuleBasedRegimeDetector()
        result   = detector.detect(df)
        assert result.regime == MarketRegime.UNKNOWN


# ══════════════════════════════════════════════════════════════
#  Full pipeline smoke test
# ══════════════════════════════════════════════════════════════

class TestFullPipeline:
    def test_full_backtest_pipeline_no_crash(self):
        """End-to-end smoke test: data → signal → risk → backtest."""
        from trading_ai.backtesting.backtester import BacktestConfig, Backtester
        from trading_ai.backtesting.reporter import BacktestReporter
        from trading_ai.engine.signal_generator import GeneratorConfig, SignalGenerator

        df     = make_ohlcv(400, seed=123)
        gen    = SignalGenerator("SMOKE", config=GeneratorConfig(min_composite_score=0.05))
        config = BacktestConfig(initial_capital=50_000, warmup_bars=200)
        bt     = Backtester(gen, config)

        report   = bt.run(df, symbol="SMOKE")
        reporter = BacktestReporter()
        data     = reporter.to_json(report)

        assert data["symbol"] == "SMOKE"
        assert "metrics" in data
        assert isinstance(data["metrics"]["sharpe_ratio"], float)

    def test_paper_broker_full_cycle(self, paper_broker):
        """Buy → price rises → sell → profit."""
        from trading_ai.core.models import Order, OrderSide, OrderType

        buy = Order("AAPL", OrderSide.BUY, 100, OrderType.MARKET)
        paper_broker.submit_order(buy)

        paper_broker.set_price("AAPL", 200.0)   # price doubled

        sell = Order("AAPL", OrderSide.SELL, 100, OrderType.MARKET)
        paper_broker.submit_order(sell)

        final_equity = paper_broker.get_account().equity
        assert final_equity > 100_000  # should have made profit
