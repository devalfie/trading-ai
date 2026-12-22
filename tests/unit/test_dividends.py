"""Paper dividends."""

from datetime import date, datetime

import pandas as pd
import pytest

from trading_ai.brokers.paper import PaperBroker
from trading_ai.core.models import OrderSide, Position
from trading_ai.portfolio.dividends import DividendPayer

TODAY = date(2025, 6, 20)
FEED = pd.Series([0.5, 0.25, 0.3],
                 index=pd.to_datetime(["2024-06-01", "2025-06-10", "2025-07-01"]))


def _broker(side: OrderSide, opened: datetime) -> PaperBroker:
    broker = PaperBroker(initial_capital=10_000)
    broker.restore_state(10_000, [Position(symbol="KO", side=side, quantity=100,
                                     avg_entry_price=60.0, last_price=60.0, opened_at=opened)])
    return broker


@pytest.mark.parametrize(("side", "cash"), [(OrderSide.BUY, 10_025), (OrderSide.SELL, 9_975)])
def test_recent_dividend_is_paid_once_even_after_a_restart(tmp_path, side, cash):
    broker = _broker(side, datetime(2025, 1, 2))
    path = tmp_path / "paid.json"
    DividendPayer(broker, lambda _s: FEED, path).run(TODAY)
    assert DividendPayer(broker, lambda _s: FEED, path).run(TODAY) == 0.0
    assert broker.get_account().cash == pytest.approx(cash)   # old and future ones ignored


def test_no_dividend_when_bought_on_or_after_the_ex_date():
    broker = _broker(OrderSide.BUY, datetime(2025, 6, 10))
    assert DividendPayer(broker, lambda _s: FEED).run(TODAY) == 0.0


def test_feed_outage_pays_nothing():
    def down(_symbol: str) -> pd.Series:
        raise ConnectionError("offline")

    assert DividendPayer(_broker(OrderSide.BUY, datetime(2025, 1, 2)), down).run(TODAY) == 0.0
