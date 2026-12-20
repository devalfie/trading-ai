"""
Precise accounting tests for the backtester using a scripted generator,
so every fill price and P&L can be checked by hand.
"""

from __future__ import annotations

from typing import Any

import pandas as pd
import pytest

from trading_ai.backtesting.backtester import BacktestConfig, Backtester
from trading_ai.core.models import MarketRegime, Signal, SignalDirection


class ScriptedGenerator:
    """Emits a pre-set signal on given bar positions (by df length)."""

    symbol = "TEST"

    def __init__(self, script: dict[int, tuple[SignalDirection, float | None, float | None]]):
        self.script = script
        self.seen_lengths: list[int] = []

    def generate(self, df_primary: pd.DataFrame, **_):
        n = len(df_primary)
        self.seen_lengths.append(n)
        if n not in self.script:
            return None
        direction, stop, target = self.script[n]
        close = float(df_primary["close"].iloc[-1])
        return Signal(symbol="TEST", direction=direction, confidence=1.0, components=(),
                      regime=MarketRegime.UNKNOWN, timestamp=df_primary.index[-1],
                      entry_price=close, stop_loss=stop, take_profit=target)


def _frame(rows: list[tuple[float, float, float, float]]) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=len(rows), freq="D", tz="UTC")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx).assign(volume=1e6)


def _cfg(**kw) -> BacktestConfig:
    base: dict[str, Any] = dict(engine="legacy", initial_capital=10_000, commission_pct=0.0, slippage_pct=0.0, spread_pct=0.0,
                warmup_bars=2, lookback_window=0)
    base.update(kw)
    return BacktestConfig(**base)


def _flat(n: int, price: float = 100.0) -> list[tuple[float, float, float, float]]:
    return [(price, price, price, price)] * n


def test_signal_fills_at_next_open_not_signal_close():
    rows = _flat(3) + [(100, 101, 99, 100), (105, 106, 104, 105), (105, 105, 105, 105)]
    gen = ScriptedGenerator({4: (SignalDirection.LONG, None, None)})  # decided on bar index 3
    rep = Backtester(gen, _cfg()).run(_frame(rows))
    trade = rep.trades.iloc[0]
    assert trade["entry_price"] == pytest.approx(105)  # bar 4's open, not bar 3's close (100)
    # Generator never saw a bar beyond the one it decided on
    assert max(gen.seen_lengths) <= len(rows) - 1


def test_short_equity_is_marked_correctly():
    # Short at 100, price rises to 110 → equity should fall, not rise.
    rows = _flat(4) + [(100, 100, 100, 100), (110, 110, 110, 110), (110, 110, 110, 110)]
    gen = ScriptedGenerator({4: (SignalDirection.SHORT, None, None)})
    rep = Backtester(gen, _cfg()).run(_frame(rows))
    trade = rep.trades.iloc[0]
    qty = trade["quantity"]
    assert trade["pnl"] == pytest.approx(-10 * qty)
    assert rep.equity_curve.max() <= 10_000 + 1e-6
    assert rep.equity_curve.iloc[-1] == pytest.approx(10_000 - 10 * qty)


def test_gap_through_stop_fills_at_open():
    rows = _flat(4) + [(100, 100, 100, 100), (90, 91, 89, 90), (90, 90, 90, 90)]
    gen = ScriptedGenerator({4: (SignalDirection.LONG, 95.0, 120.0)})
    rep = Backtester(gen, _cfg()).run(_frame(rows))
    trade = rep.trades.iloc[0]
    assert trade["reason"] == "stop_loss_gap"
    assert trade["exit_price"] == pytest.approx(90)  # not the 95 stop


def test_intrabar_stop_fills_at_stop_and_stop_wins_ties():
    rows = _flat(4) + [(100, 100, 100, 100), (100, 130, 94, 100), (100, 100, 100, 100)]
    gen = ScriptedGenerator({4: (SignalDirection.LONG, 95.0, 120.0)})
    trade = Backtester(gen, _cfg()).run(_frame(rows)).trades.iloc[0]
    assert trade["reason"] == "stop_loss" and trade["exit_price"] == pytest.approx(95)
    assert trade["holding_bars"] == 1


def test_costs_reduce_pnl_and_cash_balances():
    rows = _flat(4) + [(100, 100, 100, 100), (110, 110, 110, 110), (110, 110, 110, 110)]
    gen = ScriptedGenerator({4: (SignalDirection.LONG, None, None)})
    free = Backtester(gen, _cfg()).run(_frame(rows))
    gen2 = ScriptedGenerator({4: (SignalDirection.LONG, None, None)})
    costly = Backtester(gen2, _cfg(commission_pct=0.01)).run(_frame(rows))
    assert costly.trades["pnl"].iloc[0] < free.trades["pnl"].iloc[0]
    # Final equity equals initial capital plus realised P&L (minus entry commission)
    t = costly.trades.iloc[0]
    entry_comm = t["entry_price"] * t["quantity"] * 0.01
    assert costly.equity_curve.iloc[-1] == pytest.approx(10_000 + t["pnl"] - entry_comm)


def test_trade_start_keeps_early_bars_out_of_trading():
    rows = _flat(30)
    gen = ScriptedGenerator({5: (SignalDirection.LONG, None, None)})
    rep = Backtester(gen, _cfg()).run(_frame(rows), trade_start=20)
    assert rep.trades.empty
    assert min(gen.seen_lengths) == 21


def test_benchmark_and_exposure_reported():
    rows = [(p, p, p, p) for p in range(100, 130)]
    gen = ScriptedGenerator({})
    rep = Backtester(gen, _cfg()).run(_frame(rows))
    assert rep.benchmark_return == pytest.approx(129 / 101 - 1)
    assert rep.exposure == 0
    assert rep.excess_return == pytest.approx(-rep.benchmark_return)


def test_trailing_stop_follows_best_price_and_never_loosens():
    # Enter at 100, rally to 120 (trail 10% → 108), then fall through 108
    rows = _flat(4) + [(100, 100, 100, 100), (110, 120, 110, 118), (117, 118, 112, 113),
                       (112, 112, 105, 106), (106, 106, 106, 106)]
    gen = ScriptedGenerator({4: (SignalDirection.LONG, None, None)})
    trade = Backtester(gen, _cfg(trailing_stop_pct=0.10)).run(_frame(rows)).trades.iloc[0]
    assert trade["reason"] == "stop_loss"
    assert trade["exit_price"] == pytest.approx(108)


def test_trailing_stop_for_shorts():
    rows = _flat(4) + [(100, 100, 100, 100), (90, 90, 80, 82), (83, 86, 82, 85),
                       (86, 95, 86, 94), (94, 94, 94, 94)]
    gen = ScriptedGenerator({4: (SignalDirection.SHORT, None, None)})
    trade = Backtester(gen, _cfg(trailing_stop_pct=0.10)).run(_frame(rows)).trades.iloc[0]
    assert trade["reason"] == "stop_loss" and trade["exit_price"] == pytest.approx(88)


def test_time_stop_exits_at_open_after_n_bars():
    rows = _flat(4) + [(100, 100, 100, 100)] + [(100 + k, 100 + k, 100 + k, 100 + k) for k in range(1, 8)]
    gen = ScriptedGenerator({4: (SignalDirection.LONG, None, None)})
    trade = Backtester(gen, _cfg(max_holding_bars=3)).run(_frame(rows)).trades.iloc[0]
    assert trade["reason"] == "time_stop"
    assert trade["holding_bars"] == 3
    assert trade["exit_price"] == pytest.approx(103)
