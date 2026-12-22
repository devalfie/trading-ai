"""
tests/unit/test_decision_engine.py
===============================
Unit tests for the decision engine behavior.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pandas as pd

from trading_ai.brokers.base import AccountInfo, AssetClass, AssetInfo
from trading_ai.core.models import (
    MarketRegime,
    Order,
    OrderSide,
    OrderStatus,
    RiskParameters,
    Signal,
    SignalDirection,
    TimeFrame,
)
from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig


class DummyBroker:
    def __init__(self, shortable: bool = True) -> None:
        self.shortable = shortable
        self.submitted_orders: list[Order] = []

    def connect(self) -> None:
        pass

    def disconnect(self) -> None:
        pass

    def is_connected(self) -> bool:
        return True

    def get_account(self) -> AccountInfo:
        return AccountInfo(
            account_id="TEST",
            cash=100_000.0,
            equity=100_000.0,
            buying_power=100_000.0,
        )

    def get_positions(self) -> list:
        return []

    def get_position(self, symbol: str):
        return None

    def submit_order(self, order: Order) -> Order:
        order.status = OrderStatus.SUBMITTED
        self.submitted_orders.append(order)
        return order

    def cancel_order(self, order_id: str) -> bool:
        return True

    def get_order_status(self, order_id: str) -> Order:
        raise NotImplementedError

    def get_open_orders(self, symbol: str | None = None) -> list[Order]:
        return []

    def get_bars(self, symbol: str, timeframe: TimeFrame, start: datetime, end: datetime | None = None, limit: int | None = None) -> pd.DataFrame:
        return pd.DataFrame()

    def get_latest_price(self, symbol: str) -> float:
        return 100.0

    def get_asset_info(self, symbol: str) -> AssetInfo:
        return AssetInfo(
            symbol=symbol,
            name=symbol,
            asset_class=AssetClass.STOCK,
            exchange="TEST",
            tradeable=True,
            marginable=True,
            shortable=self.shortable,
        )


class DummyGenerator:
    def __init__(self, signal: Signal) -> None:
        self.signal = signal

    def generate(self, df_primary: pd.DataFrame) -> Signal:
        return self.signal


def _make_signal(direction: SignalDirection) -> Signal:
    return Signal(
        symbol="AAPL",
        direction=direction,
        confidence=0.8,
        components=(),
        regime=MarketRegime.TRENDING_BULL,
        timestamp=datetime.now(UTC),
        entry_price=150.0,
    )


def _make_engine(broker: DummyBroker, allow_short: bool) -> DecisionEngine:
    generator = DummyGenerator(_make_signal(SignalDirection.SHORT))
    engine = DecisionEngine(
        broker=broker,  # type: ignore[arg-type]
        signal_generators={"AAPL": generator},  # type: ignore[dict-item]
        risk_params=RiskParameters(),
        config=EngineConfig(paper_mode=True, trading_enabled=True, allow_short=allow_short),
        initial_capital=100_000.0,
    )
    return engine


def test_skip_short_signal_when_short_disabled() -> None:
    broker = DummyBroker(shortable=True)
    engine = _make_engine(broker, allow_short=False)
    df = pd.DataFrame({"close": [150.0], "volume": [1e6]})

    engine.on_bar("AAPL", df)

    assert len(broker.submitted_orders) == 0


def test_skip_short_signal_when_asset_not_shortable() -> None:
    broker = DummyBroker(shortable=False)
    engine = _make_engine(broker, allow_short=True)
    df = pd.DataFrame({"close": [150.0], "volume": [1e6]})

    engine.on_bar("AAPL", df)

    assert len(broker.submitted_orders) == 0


def test_submit_long_signal_with_trading_enabled() -> None:
    broker = DummyBroker(shortable=False)
    signal = _make_signal(SignalDirection.LONG)
    generator = DummyGenerator(signal)
    engine = DecisionEngine(
        broker=broker,  # type: ignore[arg-type]
        signal_generators={"AAPL": generator},  # type: ignore[dict-item]
        risk_params=RiskParameters(),
        config=EngineConfig(paper_mode=True, trading_enabled=True, allow_short=True),
        initial_capital=100_000.0,
    )
    df = pd.DataFrame({"close": [150.0], "volume": [1e6]})

    engine.on_bar("AAPL", df)

    assert len(broker.submitted_orders) == 1
    assert broker.submitted_orders[0].side == OrderSide.BUY


def test_paused_engine_places_no_orders() -> None:
    broker = DummyBroker(shortable=False)
    engine = DecisionEngine(
        broker=broker,  # type: ignore[arg-type]
        signal_generators={"AAPL": DummyGenerator(_make_signal(SignalDirection.LONG))},  # type: ignore[dict-item]
        risk_params=RiskParameters(),
        config=EngineConfig(paper_mode=True, trading_enabled=True, allow_short=True),
        initial_capital=100_000.0,
    )
    df = pd.DataFrame({"close": [150.0], "volume": [1e6]})

    engine.pause("test")
    assert engine.on_bar("AAPL", df) is not None
    assert broker.submitted_orders == []

    engine.resume()
    engine.on_bar("AAPL", df)
    assert len(broker.submitted_orders) == 1


def test_default_config_opens_no_shorts_but_a_sell_signal_still_closes_a_long() -> None:
    from trading_ai.brokers.paper import PaperBroker

    broker = PaperBroker(initial_capital=100_000.0)
    broker.connect()
    broker.set_price("AAPL", 150.0)
    generator = DummyGenerator(_make_signal(SignalDirection.LONG))
    engine = DecisionEngine(broker=broker, signal_generators={"AAPL": generator},  # type: ignore[dict-item]
                            config=EngineConfig(min_bars_between_signals=0))
    df = pd.DataFrame({"close": [150.0], "volume": [1e6]})

    engine.on_bar("AAPL", df)
    held = broker.get_position("AAPL")
    assert held is not None and held.side == OrderSide.BUY

    generator.signal = _make_signal(SignalDirection.SHORT)
    engine.on_bar("AAPL", df)
    assert broker.get_position("AAPL") is None   # closed, not flipped to a short
    engine.on_bar("AAPL", df)
    assert broker.get_position("AAPL") is None
