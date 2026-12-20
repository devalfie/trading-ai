"""Backtester on the live engine (trading_ai.sim.backtest)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from tests.conftest import make_ohlcv
from trading_ai.backtesting.backtester import BacktestConfig, Backtester
from trading_ai.core.models import TimeFrame
from trading_ai.engine.signal_generator import GeneratorConfig, SignalGenerator
from trading_ai.sim.backtest import infer_timeframe, round_trips
from trading_ai.sim.runner import OrderRecord

T0 = datetime(2024, 1, 1, tzinfo=UTC)


def _o(day: int, side: str, qty: float, price: float, comm: float = 0.0) -> OrderRecord:
    return OrderRecord(T0 + timedelta(days=day), "X", side, qty, "filled", price, f"d{day}", comm)


def test_round_trips_open_add_partial_close_and_flip():
    trades = round_trips([
        _o(0, "buy", 10, 100, comm=1.0),
        _o(1, "buy", 10, 110, comm=1.0),     # avg 105, 2.0 commission carried
        _o(2, "sell", 5, 120, comm=0.5),     # partial close: 5 @ +15
        _o(3, "sell", 25, 90, comm=2.5),     # close 15 @ -15, flip to short 10 @ 90
        _o(4, "buy", 10, 80, comm=1.0),      # cover short @ +10
    ])
    assert list(trades["side"]) == ["buy", "buy", "sell"]
    assert list(trades["quantity"]) == [5, 15, 10]
    assert trades["pnl"].iloc[0] == pytest.approx(5 * 15 - 0.5 - 0.5)
    assert trades["pnl"].iloc[1] == pytest.approx(15 * -15 - 1.5 - 2.5 * 15 / 25)
    assert trades["pnl"].iloc[2] == pytest.approx(10 * 10 - 2.5 * 10 / 25 - 1.0)
    assert trades["commission"].sum() == pytest.approx(6.0)


def test_round_trips_ignore_rejected_orders():
    rec = OrderRecord(T0, "X", "buy", 10, "rejected", None, "", 0.0)
    assert round_trips([rec]).empty


@pytest.mark.parametrize("freq,tf", [("B", TimeFrame.D1), ("D", TimeFrame.D1),
                                     ("h", TimeFrame.H1), ("15min", TimeFrame.M15),
                                     ("W", TimeFrame.W1)])
def test_infer_timeframe(freq, tf):
    assert infer_timeframe(pd.date_range("2024-01-01", periods=50, freq=freq, tz="UTC")) == tf


def test_backtester_defaults_to_the_live_engine_and_reports_consistently():
    df = make_ohlcv(420, seed=7, volatility=0.02)
    cfg = BacktestConfig(warmup_bars=260)
    assert cfg.engine == "live"
    gen = SignalGenerator("S", config=GeneratorConfig(min_composite_score=0.05))
    rep = Backtester(gen, cfg).run(df, "S")
    assert rep.equity_curve.iloc[0] == cfg.initial_capital
    assert rep.equity_curve.index[0] == df.index[259]
    assert len(rep.equity_curve) == len(df) - 260     # next-open: the last bar can't fill
    assert not rep.trades.empty and "pnl" in rep.trades
    assert rep.benchmark_return == pytest.approx(
        df["close"].iloc[-2] / df["close"].iloc[259] - 1)
    assert 0.0 <= (rep.exposure or 0.0) <= 1.0
    assert rep.signals


def test_live_backtest_respects_trade_start():
    df = make_ohlcv(400, seed=3)
    rep = Backtester(SignalGenerator("S"), BacktestConfig(warmup_bars=100)).run(
        df, "S", trade_start=300)
    assert rep.equity_curve.index[0] == df.index[299]
    with pytest.raises(ValueError):
        Backtester(SignalGenerator("S"), BacktestConfig()).run(df.iloc[:150], "S")
