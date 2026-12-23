from datetime import UTC, date, datetime, timedelta

import pandas as pd

from trading_ai.brokers.paper import PaperBroker
from trading_ai.core.models import OrderSide, Position
from trading_ai.portfolio.accruals import paper_accruals

NOW = datetime(2026, 12, 21, 15, tzinfo=UTC)


def _broker() -> PaperBroker:
    broker = PaperBroker(initial_capital=100_000)
    broker.restore_state(50_000, [Position(
        symbol="AAPL", side=OrderSide.BUY, quantity=10, avg_entry_price=100.0,
        last_price=100.0, opened_at=NOW - timedelta(days=90))])
    return broker


def test_dividends_are_paid_once_a_day_and_once_each(tmp_path, monkeypatch):
    monkeypatch.delenv("TRADING_SWEEP_ENABLED", raising=False)
    calls = []

    def feed(symbol):
        calls.append(symbol)
        return pd.Series({pd.Timestamp(date(2026, 12, 18)): 0.5})

    broker = _broker()
    hooks = paper_accruals(broker, provider=None, book="main", persist=True,
                           data_dir=tmp_path, feed=feed)
    for _ in range(3):
        for hook in hooks:
            hook(NOW)

    assert broker.get_account().cash == 50_005
    assert calls == ["AAPL"]
    assert (tmp_path / "dividends_paid_main.json").exists()


def test_sweep_joins_unless_turned_off(tmp_path, monkeypatch):
    kwargs = {"provider": None, "book": None, "persist": False,
              "data_dir": tmp_path, "feed": lambda s: pd.Series(dtype=float)}
    monkeypatch.delenv("TRADING_SWEEP_ENABLED", raising=False)
    assert len(paper_accruals(_broker(), **kwargs)) == 2
    monkeypatch.setenv("TRADING_SWEEP_ENABLED", "false")
    assert len(paper_accruals(_broker(), **kwargs)) == 1
