"""The price falls by a dividend on its ex-date. That must not set off a stop-loss."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from sqlalchemy import create_engine, inspect, text

from trading_ai.brokers.paper import CommissionModel, PaperBroker, SlippageModel
from trading_ai.core.models import Order, OrderSide
from trading_ai.engine.exits import ExitManager, Quote
from trading_ai.portfolio.dividends import DividendStops
from trading_ai.storage.exits import ExitStore

NOW = datetime(2004, 11, 15, 15, 0, tzinfo=UTC)     # Microsoft's $3 special dividend
TODAY = NOW.date()


def feed(*paid: tuple[date, float]) -> Any:
    return lambda _sym: pd.Series([d for _, d in paid], dtype=float,
                                  index=pd.DatetimeIndex([pd.Timestamp(t) for t, _ in paid]))


def held(exits: ExitManager | None = None, side: OrderSide = OrderSide.BUY,
         opened: datetime = NOW - timedelta(days=4)) -> tuple[PaperBroker, ExitManager]:
    """MSFT traded at 29.97 on 11 Nov."""
    b = PaperBroker(100_000, commission=CommissionModel(pct_fee=0), slippage=SlippageModel(0))
    b.connect()
    b.set_price("MSFT", 29.97)
    b.submit_order(Order(symbol="MSFT", side=side, quantity=100))
    b.get_position("MSFT").opened_at = opened            # type: ignore[union-attr]
    exits = exits or ExitManager()
    stop, target = (28.9, 31.6) if side == OrderSide.BUY else (31.0, 28.4)
    exits.set_levels("MSFT", side, 29.97, stop, target)
    return b, exits


def sold_at(b: PaperBroker, exits: ExitManager, price: float) -> list[str]:
    closed: list[str] = []
    for at in (NOW - timedelta(seconds=60), NOW):        # two fresh quotes, as live
        closed += exits.check_between_bars(
            b.get_positions(), {"MSFT": Quote(price, at)}, NOW, lambda *_: None)
    return closed


def test_a_dividend_does_not_set_off_the_stop() -> None:
    b, exits = held()
    assert sold_at(b, exits, 27.4) == ["MSFT"]           # what happened before this fix

    b, exits = held()
    DividendStops(b, exits, None, feed((TODAY, 3.0)))(NOW)
    levels = exits.levels("MSFT")
    assert levels is not None
    assert (levels.stop_loss, levels.take_profit, levels.best_price) == pytest.approx(
        (25.9, 28.6, 26.97))
    assert sold_at(b, exits, 27.4) == []
    assert sold_at(b, exits, 25.8) == ["MSFT"]           # a real fall still sells


def test_each_dividend_comes_off_once_also_after_a_restart_or_new_levels(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 't.db'}")
    b, exits = held(ExitManager(store=ExitStore(engine, "paper:x")))
    DividendStops(b, exits, None, feed((TODAY, 3.0)))(NOW)

    again = ExitManager(store=ExitStore(engine, "paper:x"))
    DividendStops(b, again, None, feed((TODAY, 3.0)))(NOW)
    assert again.levels("MSFT").stop_loss == pytest.approx(25.9)     # type: ignore[union-attr]

    again.set_levels("MSFT", OrderSide.BUY, 27.0, 26.5, None)        # stop raised later that day
    DividendStops(b, again, None, feed((TODAY, 3.0)))(NOW)
    assert again.levels("MSFT").stop_loss == 26.5                    # type: ignore[union-attr]


@pytest.mark.parametrize(("opened", "ex"), [
    (NOW, TODAY),                                        # bought on the ex-date itself
    (NOW - timedelta(days=4), TODAY + timedelta(days=1)),            # not yet ex
    (NOW - timedelta(days=90), TODAY - timedelta(days=40)),          # old history
])
def test_other_dividends_are_left_alone(opened: datetime, ex: date) -> None:
    b, exits = held(opened=opened)
    DividendStops(b, exits, None, feed((ex, 3.0)))(NOW)
    assert exits.levels("MSFT").stop_loss == 28.9                    # type: ignore[union-attr]


@pytest.mark.parametrize("amount", [9.0, -3.0, float("nan")])
def test_an_unbelievable_amount_leaves_the_stop_and_says_so_once(amount: float) -> None:
    b, exits = held()
    said: list[tuple[str, str, bool]] = []
    stops = DividendStops(b, exits, None, feed((TODAY, amount)), alert=lambda *a: said.append(a))
    stops(NOW)
    stops(NOW + timedelta(hours=2))
    assert exits.levels("MSFT").stop_loss == 28.9                    # type: ignore[union-attr]
    assert len(said) == 1 and said[0][1:] == ("MSFT", True)


def test_a_dividend_listed_late_or_after_a_failed_read_is_still_picked_up() -> None:
    b, exits = held()
    asked: list[datetime] = []
    clock = [NOW.replace(hour=14, minute=31)]            # 09:31 in New York

    def late(sym: str) -> pd.Series:
        asked.append(clock[0])
        if len(asked) == 1:
            raise ConnectionError("feed down")
        return feed()(sym) if len(asked) == 2 else feed((TODAY, 3.0))(sym)

    stops = DividendStops(b, exits, None, late)
    for minute in range(20):
        clock[0] = NOW.replace(hour=14, minute=31 + minute)
        stops(clock[0])
    assert [t.minute for t in asked] == [31, 41, 46]     # not every minute
    assert exits.levels("MSFT").stop_loss == pytest.approx(25.9)     # type: ignore[union-attr]


def test_a_shorts_stop_comes_down_too() -> None:
    b, exits = held(side=OrderSide.SELL)
    DividendStops(b, exits, None, feed((TODAY, 3.0)))(NOW)
    assert exits.levels("MSFT").stop_loss == pytest.approx(28.0)     # type: ignore[union-attr]


def test_levels_on_hold_or_kept_by_the_broker_are_not_touched() -> None:
    b, exits = held()
    exits.hold("MSFT")                                   # a split not yet applied
    stops = DividendStops(b, exits, None, feed((TODAY, 3.0)))
    stops(NOW)
    assert exits.levels("MSFT").stop_loss == 28.9                    # type: ignore[union-attr]
    exits.release("MSFT")
    stops(NOW)
    assert exits.levels("MSFT").stop_loss == pytest.approx(25.9)     # type: ignore[union-attr]

    b, exits = held()
    exits.set_levels("MSFT", OrderSide.BUY, 29.97, 28.9, 31.6, broker_managed=True)
    DividendStops(b, exits, None, feed((TODAY, 3.0)))(NOW)
    assert exits.levels("MSFT").stop_loss == 28.9                    # type: ignore[union-attr]


def test_a_database_from_before_gets_the_new_column(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    ExitStore(engine, "paper:x").save("MSFT", {"side": "buy", "stop_loss": 28.9})
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE protective_exits DROP COLUMN dividends_to"))
    exits = ExitManager(store=ExitStore(engine, "paper:x"))
    assert "dividends_to" in {c["name"] for c in inspect(engine).get_columns("protective_exits")}
    assert exits.levels("MSFT").stop_loss == 28.9                    # type: ignore[union-attr]
