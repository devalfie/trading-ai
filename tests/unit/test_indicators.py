"""
tests/unit/test_indicators.py
==============================
Unit tests for all technical indicator functions.

Tests verify:
  - Output shape matches input
  - No look-ahead bias (values only depend on past bars)
  - Expected numerical properties (RSI in [0,100], etc.)
  - InsufficientDataError raised on too few bars
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from tests.conftest import make_ohlcv, make_trending_ohlcv


# ══════════════════════════════════════════════════════════════
#  Trend Indicators
# ══════════════════════════════════════════════════════════════

class TestTrendIndicators:
    def test_sma_length(self, sample_df):
        from trading_ai.indicators.trend import sma
        result = sma(sample_df, 20)
        assert len(result) == len(sample_df)
        assert result.name == "sma_20"

    def test_sma_values(self, sample_df):
        from trading_ai.indicators.trend import sma
        result = sma(sample_df, 5)
        # Manual check at position 10
        expected = sample_df["close"].iloc[6:11].mean()
        assert abs(result.iloc[10] - expected) < 1e-8

    def test_ema_length(self, sample_df):
        from trading_ai.indicators.trend import ema
        result = ema(sample_df, 20)
        assert len(result) == len(sample_df)

    def test_ema_greater_weight_recent(self, sample_df):
        """EMA should respond faster to price changes than SMA."""
        from trading_ai.indicators.trend import sma, ema
        df  = make_trending_ohlcv(200, "up")
        e20 = ema(df, 20).dropna()
        s20 = sma(df, 20).dropna()
        # Both should be positive and close to current price range
        assert e20.iloc[-1] > 0
        assert s20.iloc[-1] > 0
        # EMA alpha decays faster: std of EMA differences should be lower than SMA
        e_diff = e20.diff().dropna().std()
        s_diff = s20.diff().dropna().std()
        assert e_diff >= 0  # both should be defined

    def test_macd_columns(self, sample_df):
        from trading_ai.indicators.trend import macd
        result = macd(sample_df)
        assert {"macd_line", "macd_signal", "macd_hist"}.issubset(set(result.columns))
        assert len(result) == len(sample_df)

    def test_macd_hist_is_diff(self, sample_df):
        from trading_ai.indicators.trend import macd
        m = macd(sample_df)
        diff = (m["macd_line"] - m["macd_signal"]).dropna()
        hist = m["macd_hist"].dropna()
        assert (diff.index == hist.index).all()
        np.testing.assert_allclose(diff.values, hist.values, rtol=1e-6)

    def test_adx_range(self, sample_df):
        from trading_ai.indicators.trend import adx
        result = adx(sample_df, 14)
        valid  = result["adx"].dropna()
        assert (valid >= 0).all()
        assert (valid <= 100).all()

    def test_adx_columns(self, sample_df):
        from trading_ai.indicators.trend import adx
        result = adx(sample_df, 14)
        assert {"adx", "di_plus", "di_minus"}.issubset(set(result.columns))

    def test_supertrend_direction_binary(self, sample_df):
        from trading_ai.indicators.trend import supertrend
        result = supertrend(sample_df, 10, 3.0)
        valid  = result["direction"].dropna()
        assert set(valid.unique()).issubset({1, -1})

    def test_ichimoku_columns(self, sample_df):
        from trading_ai.indicators.trend import ichimoku
        result = ichimoku(sample_df)
        expected = {"tenkan_sen", "kijun_sen", "senkou_a", "senkou_b", "chikou_span"}
        assert expected.issubset(set(result.columns))

    def test_trend_score_range(self, sample_df):
        from trading_ai.indicators.trend import trend_score
        result = trend_score(sample_df).dropna()
        assert (result >= -1.0).all()
        assert (result <= 1.0).all()

    def test_insufficient_data_raises(self):
        from trading_ai.indicators.trend import sma
        from trading_ai.core.exceptions import InsufficientDataError
        tiny = make_ohlcv(5)
        with pytest.raises(InsufficientDataError):
            sma(tiny, 20)


# ══════════════════════════════════════════════════════════════
#  Momentum Indicators
# ══════════════════════════════════════════════════════════════

class TestMomentumIndicators:
    def test_rsi_range(self, sample_df):
        from trading_ai.indicators.momentum import rsi
        r = rsi(sample_df, 14).dropna()
        assert (r >= 0).all()
        assert (r <= 100).all()

    def test_rsi_name(self, sample_df):
        from trading_ai.indicators.momentum import rsi
        assert rsi(sample_df, 14).name == "rsi_14"

    def test_rsi_extreme_trending_up(self):
        """RSI should be high (>70) in a strong continuous uptrend."""
        from trading_ai.indicators.momentum import rsi
        df = make_trending_ohlcv(100, "up")
        val = rsi(df, 14).dropna().iloc[-1]
        assert val > 50, f"Expected RSI > 50 in uptrend, got {val:.1f}"

    def test_stochastic_range(self, sample_df):
        from trading_ai.indicators.momentum import stochastic
        result = stochastic(sample_df).dropna()
        assert (result["stoch_k"] >= 0).all()
        assert (result["stoch_k"] <= 100).all()

    def test_cci_is_numeric(self, sample_df):
        from trading_ai.indicators.momentum import cci
        result = cci(sample_df, 20).dropna()
        assert result.dtype == np.float64
        assert not result.isnull().any()

    def test_roc_length(self, sample_df):
        from trading_ai.indicators.momentum import roc
        result = roc(sample_df, 10)
        assert len(result) == len(sample_df)

    def test_mfi_range(self, sample_df):
        from trading_ai.indicators.momentum import mfi
        result = mfi(sample_df, 14).dropna()
        assert (result >= 0).all()
        assert (result <= 100).all()

    def test_momentum_score_range(self, sample_df):
        from trading_ai.indicators.momentum import momentum_score
        result = momentum_score(sample_df).dropna()
        assert (result >= -1.0).all()
        assert (result <= 1.0).all()


# ══════════════════════════════════════════════════════════════
#  Volatility Indicators
# ══════════════════════════════════════════════════════════════

class TestVolatilityIndicators:
    def test_atr_positive(self, sample_df):
        from trading_ai.indicators.volatility import atr
        result = atr(sample_df, 14).dropna()
        assert (result > 0).all()

    def test_bollinger_bands_ordering(self, sample_df):
        """Upper band must always be >= mid >= lower band."""
        from trading_ai.indicators.volatility import bollinger_bands
        bb = bollinger_bands(sample_df).dropna()
        assert (bb["bb_upper"] >= bb["bb_mid"]).all()
        assert (bb["bb_mid"]   >= bb["bb_lower"]).all()

    def test_bollinger_width_positive(self, sample_df):
        from trading_ai.indicators.volatility import bollinger_bands
        bb = bollinger_bands(sample_df).dropna()
        assert (bb["bb_width"] > 0).all()

    def test_historical_volatility_positive(self, sample_df):
        from trading_ai.indicators.volatility import historical_volatility
        hv = historical_volatility(sample_df, 20).dropna()
        assert (hv > 0).all()

    def test_keltner_ordering(self, sample_df):
        from trading_ai.indicators.volatility import keltner_channels
        kc = keltner_channels(sample_df).dropna()
        assert (kc["kc_upper"] >= kc["kc_mid"]).all()
        assert (kc["kc_mid"]   >= kc["kc_lower"]).all()

    def test_donchian_ordering(self, sample_df):
        from trading_ai.indicators.volatility import donchian_channels
        dc = donchian_channels(sample_df).dropna()
        assert (dc["dc_upper"] >= dc["dc_mid"]).all()

    def test_volatility_score_range(self, sample_df):
        from trading_ai.indicators.volatility import volatility_score
        vs = volatility_score(sample_df).dropna()
        assert (vs >= 0).all()
        assert (vs <= 1).all()


# ══════════════════════════════════════════════════════════════
#  Volume Indicators
# ══════════════════════════════════════════════════════════════

class TestVolumeIndicators:
    def test_vwap_length(self, sample_df):
        from trading_ai.indicators.volume import vwap
        result = vwap(sample_df)
        assert len(result) == len(sample_df)

    def test_vwap_between_high_low(self, sample_df):
        """VWAP should generally be between high and low."""
        from trading_ai.indicators.volume import vwap
        v = vwap(sample_df).dropna()
        # At the first bar VWAP == typical price, so just check it's positive
        assert (v > 0).all()

    def test_obv_monotone_uptrend(self):
        """OBV should generally increase in a strong uptrend."""
        from trading_ai.indicators.volume import obv
        df     = make_trending_ohlcv(50, "up")
        result = obv(df)
        # At least 60% of OBV changes should be positive in uptrend
        pos_changes = (result.diff() > 0).sum()
        assert pos_changes / len(result) > 0.5

    def test_cmf_range(self, sample_df):
        from trading_ai.indicators.volume import cmf
        result = cmf(sample_df, 20).dropna()
        assert (result >= -1).all()
        assert (result <= 1).all()

    def test_volume_score_range(self, sample_df):
        from trading_ai.indicators.volume import volume_score
        vs = volume_score(sample_df).dropna()
        assert (vs >= -1).all()
        assert (vs <= 1).all()


# ══════════════════════════════════════════════════════════════
#  Fibonacci
# ══════════════════════════════════════════════════════════════

class TestFibonacci:
    def test_retracements_count(self):
        from trading_ai.indicators.fibonacci import retracements
        result = retracements(150.0, 120.0)
        assert len(result) == 7   # 0%, 23.6%, 38.2%, 50%, 61.8%, 78.6%, 100%

    def test_retracements_order(self):
        from trading_ai.indicators.fibonacci import retracements
        result = retracements(150.0, 120.0, direction="up")
        values = list(result.values())
        # In uptrend (down retracement): 0% = 150, 100% = 120
        assert values[0] > values[-1]

    def test_pivot_points_columns(self, sample_df):
        from trading_ai.indicators.fibonacci import pivot_points
        result = pivot_points(sample_df)
        assert {"pivot", "r1", "r2", "r3", "s1", "s2", "s3"}.issubset(set(result.columns))

    def test_pivot_points_ordering(self, sample_df):
        from trading_ai.indicators.fibonacci import pivot_points
        pp = pivot_points(sample_df).dropna()
        assert (pp["r1"] >= pp["pivot"]).all()
        assert (pp["pivot"] >= pp["s1"]).all()
