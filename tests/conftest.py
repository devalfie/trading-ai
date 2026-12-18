"""
tests/conftest.py
=================
Shared pytest fixtures for unit and integration tests.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest


# ══════════════════════════════════════════════════════════════
#  OHLCV data generators
# ══════════════════════════════════════════════════════════════

def make_ohlcv(
    n_bars: int = 300,
    start_price: float = 100.0,
    trend: float = 0.0002,          # daily drift
    volatility: float = 0.015,      # daily vol
    seed: int = 42,
) -> pd.DataFrame:
    """
    Generate a realistic synthetic OHLCV DataFrame using a GBM process.

    Parameters
    ----------
    n_bars      : Number of bars
    start_price : Starting price
    trend       : Per-bar drift (0.0002 ≈ slight uptrend)
    volatility  : Per-bar standard deviation (0.015 ≈ 15% annual daily)
    seed        : RNG seed for reproducibility
    """
    rng    = np.random.default_rng(seed)
    dates  = pd.date_range("2020-01-01", periods=n_bars, freq="B", tz="UTC")
    price  = start_price
    rows   = []

    for i in range(n_bars):
        ret   = rng.normal(trend, volatility)
        open_ = price
        close = price * (1 + ret)
        high  = max(open_, close) * (1 + abs(rng.normal(0, 0.003)))
        low   = min(open_, close) * (1 - abs(rng.normal(0, 0.003)))
        vol   = abs(rng.normal(1_000_000, 300_000))
        rows.append({"open": open_, "high": high, "low": low,
                     "close": close, "volume": vol})
        price = close

    return pd.DataFrame(rows, index=dates)


def make_trending_ohlcv(n_bars: int = 300, direction: str = "up") -> pd.DataFrame:
    """Generate a clearly trending dataset for strategy testing."""
    drift = 0.002 if direction == "up" else -0.002
    return make_ohlcv(n_bars=n_bars, trend=drift, volatility=0.008)


def make_sideways_ohlcv(n_bars: int = 300) -> pd.DataFrame:
    """Generate a range-bound sideways dataset."""
    return make_ohlcv(n_bars=n_bars, trend=0.0, volatility=0.005)


# ══════════════════════════════════════════════════════════════
#  Fixtures
# ══════════════════════════════════════════════════════════════

@pytest.fixture(scope="session")
def sample_df() -> pd.DataFrame:
    """Standard 300-bar OHLCV dataset used in most tests."""
    return make_ohlcv(300)


@pytest.fixture(scope="session")
def large_df() -> pd.DataFrame:
    """Large 1000-bar dataset for backtesting tests."""
    return make_ohlcv(1000)


@pytest.fixture(scope="session")
def trending_df() -> pd.DataFrame:
    return make_trending_ohlcv(300, "up")


@pytest.fixture(scope="session")
def sideways_df() -> pd.DataFrame:
    return make_sideways_ohlcv(300)


@pytest.fixture
def paper_broker():
    """Fresh PaperBroker instance for each test."""
    from trading_ai.brokers.paper import PaperBroker, CommissionModel, SlippageModel
    broker = PaperBroker(
        initial_capital=100_000.0,
        commission=CommissionModel(pct_fee=0.0005),
        slippage=SlippageModel(max_bps=1.0),
    )
    broker.connect()
    broker.set_price("AAPL", 150.0)
    return broker


@pytest.fixture
def risk_params():
    from trading_ai.core.models import RiskParameters
    return RiskParameters(
        max_daily_loss_pct=0.02,
        max_weekly_loss_pct=0.05,
        max_position_size_pct=0.05,
        max_portfolio_exposure=0.80,
        max_open_positions=10,
        min_confidence=0.30,
    )


@pytest.fixture
def risk_manager(risk_params):
    from trading_ai.risk.risk_manager import RiskManager
    return RiskManager(params=risk_params)


@pytest.fixture
def signal_generator(sample_df):
    from trading_ai.engine.signal_generator import SignalGenerator, GeneratorConfig
    return SignalGenerator(
        symbol="AAPL",
        config=GeneratorConfig(min_composite_score=0.05),
    )
