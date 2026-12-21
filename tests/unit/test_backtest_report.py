"""scripts/backtest_report.py: CSV loading (split adjustment) and report figures."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pandas as pd
import pytest

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "backtest_report.py"
_spec = importlib.util.spec_from_file_location("trading_backtest_report", _PATH)
assert _spec and _spec.loader
report = importlib.util.module_from_spec(_spec)
sys.modules["trading_backtest_report"] = report
_spec.loader.exec_module(report)


def test_load_csv_back_adjusts_a_split(tmp_path: Path) -> None:
    # A 2:1 split on day 2: raw close halves, Adj Close stays smooth.
    csv = tmp_path / "p.csv"
    csv.write_text(
        "Ticker,Date,Open,High,Low,Close,Volume,Adj Close\n"
        "AAA,2020-01-02,100,102,99,100,1000,50\n"
        "AAA,2020-01-03,51,52,50,51,2000,51\n"
        "BBB,2020-01-02,10,10,10,10,5,10\n"
    )
    tape = report.load_csv(csv, ["AAA", "ZZZ"])
    assert list(tape) == ["AAA"]                       # unknown symbols are skipped
    df = tape["AAA"]
    assert str(df.index.tz) == "UTC"
    assert df["close"].tolist() == pytest.approx([50.0, 51.0])
    assert df["open"].iloc[0] == pytest.approx(50.0)
    assert df["volume"].iloc[0] == pytest.approx(2000.0)  # shares scale the other way


def test_stats_trade_and_drawdown_figures() -> None:
    idx = pd.date_range("2020-01-01", periods=40, freq="B", tz="UTC")
    equity = pd.Series([100.0 + i for i in range(20)] + [110.0 - i for i in range(20)],
                       index=idx)
    trades = pd.DataFrame([
        {"symbol": "AAA", "side": "buy", "quantity": 1, "entry_price": 10, "exit_price": 15,
         "entry_time": idx[0], "exit_time": idx[5], "pnl": 5.0, "pnl_pct": 0.5,
         "commission": 0.1},
        {"symbol": "BBB", "side": "sell", "quantity": 1, "entry_price": 10, "exit_price": 12,
         "entry_time": idx[6], "exit_time": idx[9], "pnl": -2.0, "pnl_pct": -0.2,
         "commission": 0.1},
        {"symbol": "AAA", "side": "buy", "quantity": 1, "entry_price": 10, "exit_price": 9,
         "entry_time": idx[10], "exit_time": idx[12], "pnl": -1.0, "pnl_pct": -0.1,
         "commission": 0.1},
    ])
    s = report.stats(equity, trades, orders=6, capital=100.0)
    assert s["profit"] == pytest.approx(-9.0)
    assert s["max_drawdown"] == pytest.approx(91 / 119 - 1)
    assert s["max_drawdown_cash"] == pytest.approx(-28.0)
    assert s["win_rate"] == pytest.approx(1 / 3)
    assert s["profit_factor"] == pytest.approx(5 / 3)
    assert s["biggest_win"]["pnl"] == 5.0 and s["biggest_win"]["side"] == "long"
    assert s["biggest_loss"]["symbol"] == "BBB" and s["biggest_loss"]["side"] == "short"
    assert s["longest_losing_streak"] == 2
    assert s["per_symbol"]["AAA"]["trades"] == 2
