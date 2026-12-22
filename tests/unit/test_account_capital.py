from types import SimpleNamespace

import pytest

from trading_ai.brokers.paper import PaperBroker
from trading_ai.engine.decision_engine import _PortfolioTracker
from trading_ai.main import _account_capital


def test_a_small_account_is_not_read_as_a_drawdown():
    broker = PaperBroker(initial_capital=1_000)
    snapshot = _PortfolioTracker(_account_capital(broker)).snapshot(broker)
    assert snapshot.current_drawdown == 0.0


def test_an_empty_account_is_refused():
    account = SimpleNamespace(equity=0.0)
    with pytest.raises(ValueError):
        _account_capital(SimpleNamespace(get_account=lambda: account))
