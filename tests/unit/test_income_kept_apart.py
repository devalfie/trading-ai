"""Interest on idle cash is real money but not a trading result."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import text

from trading_ai.analytics import performance as perf
from trading_ai.analytics.performance import Flow
from trading_ai.api.history import HistorySource
from trading_ai.brokers.paper import PaperBroker
from trading_ai.engine.decision_engine import DecisionEngine
from trading_ai.portfolio.accruals import paper_accruals
from trading_ai.portfolio.cash_sweep import from_env
from trading_ai.reporting.periods import month
from trading_ai.reporting.statements import build_statement
from trading_ai.storage import TradeRecorder, TradingStore
from trading_ai.storage import schema as s

DAY1 = datetime(2026, 12, 1, 15, tzinfo=UTC)
DAY2 = datetime(2026, 12, 2, 15, tzinfo=UTC)


def _book(tmp_path: Path) -> TradingStore:
    store = TradingStore(f"sqlite:///{tmp_path / 'i.db'}")
    for at, equity in ((DAY1, 100_000.0), (DAY2, 100_012.0)):
        store.record_balance(run_id="r", book="paper:a", broker="paper", cash=equity,
                             equity=equity, timestamp=at)
    store.record_income(run_id="r", book="paper:a", source="interest", amount=12.0,
                        timestamp=DAY2)
    return store


def test_interest_is_shown_apart_from_trading_profit(tmp_path: Path) -> None:
    history = HistorySource(_book(tmp_path), book="paper:a")
    summary = perf.performance_summary(history.balances(), [], [], history.interest())
    assert summary["total_pnl"] == pytest.approx(0.0)
    assert summary["interest"] == pytest.approx(12.0)
    assert summary["end_equity"] == pytest.approx(100_012.0)
    day = perf.daily_pnl(history.balances(), [], [], history.interest())[-1]
    assert (day["pnl"], day["interest"]) == (pytest.approx(0.0), pytest.approx(12.0))


def test_interest_before_the_first_balance_is_not_taken_off() -> None:
    rows = [{"timestamp": DAY1, "equity": 99_981.0}]
    days = perf.daily_pnl(rows, [], [], [Flow(DAY1.replace(hour=1), -19.0)])
    assert days[0]["pnl"] == 0.0


def test_statement_with_interest_and_dividends_reconciles(tmp_path: Path) -> None:
    store = _book(tmp_path)
    store.record_balance(run_id="r", book="paper:a", broker="paper", cash=100_015.0,
                         equity=100_015.0, timestamp=DAY2.replace(hour=16))
    store.record_income(run_id="r", book="paper:a", source="dividend", amount=3.0,
                        timestamp=DAY2.replace(hour=16))
    st = build_statement(store.engine, "paper:a", month("2026-12"))
    assert (st.interest, st.dividends) == (Decimal("12"), Decimal("3"))
    assert st.reconciles


def test_interest_never_makes_up_for_a_loss() -> None:
    broker = PaperBroker(initial_capital=100_000.0)
    broker.connect()
    engine = DecisionEngine(broker=broker, signal_generators={})
    engine.check_risk()
    broker.adjust_cash(-2_000.0)      # a trading loss
    broker.adjust_cash(500.0)         # then interest
    engine.record_income(500.0)
    snap = engine.portfolio_snapshot()
    assert snap.daily_pnl == pytest.approx(-2_000.0)


def test_total_pnl_leaves_interest_out_after_a_restart(tmp_path: Path) -> None:
    store = TradingStore(f"sqlite:///{tmp_path / 'r.db'}")
    recorder = TradeRecorder(store, broker_name="paper", mode="paper", book="paper:a")
    recorder.record_income("interest", 500.0)
    recorder.record_income("interest", -19.0)      # a sweep cost still counts as P&L
    broker = PaperBroker(initial_capital=100_481.0)   # the saved account, restored
    broker.connect()
    engine = DecisionEngine(broker=broker, signal_generators={}, initial_capital=100_000.0)
    engine.restore_income(recorder.interest_earned())
    assert engine.portfolio_snapshot().total_pnl == pytest.approx(-19.0)
    assert engine.portfolio_snapshot().current_drawdown == 0.0   # marks not moved


def test_sweep_is_on_unless_turned_off_and_reports_its_income(tmp_path: Path) -> None:
    broker = PaperBroker(initial_capital=100_000.0)
    assert from_env(broker, None, env={}, state_path=None) is not None
    assert from_env(broker, None, env={"TRADING_SWEEP_ENABLED": "false"}) is None

    class Bars:
        def get_bars(self, *_: object, **__: object):
            import pandas as pd
            index = pd.date_range("2026-11-02", periods=5, freq="B")
            return pd.DataFrame({"close": [100.0] * 5}, index=index)

    got: list[tuple[str, float]] = []
    broker.connect()
    hooks = paper_accruals(broker, Bars(), book="a", persist=False, data_dir=tmp_path,
                           feed=lambda _: {}, on_income=lambda *a: got.append(a))
    hooks[0](DAY1)                    # the first sweep only pays the spread
    assert got == [("interest", pytest.approx(-19.0))]


def test_a_version_8_database_gains_the_income_table(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'old.db'}"
    store = TradingStore(url)
    with store.engine.begin() as conn:
        conn.execute(text("DROP TABLE income"))
        conn.execute(s.schema_info.update().values(value="8"))
    store.dispose()
    again = TradingStore(url)
    assert again.income_rows() == []
