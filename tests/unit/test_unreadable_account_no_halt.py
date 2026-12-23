"""A broker read that fails is not a 100% drawdown."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pandas as pd

from trading_ai.brokers.paper import PaperBroker
from trading_ai.core.exceptions import BrokerConnectionError
from trading_ai.core.models import MarketRegime, Signal, SignalDirection
from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig


class AlwaysLong:
    def generate(self, df_primary: Any, **_: Any) -> Signal:
        price = float(df_primary["close"].iloc[-1])
        return Signal(symbol="AAPL", direction=SignalDirection.LONG, confidence=0.8,
                      components=(), regime=MarketRegime.UNKNOWN,
                      timestamp=datetime.now(UTC), risk_reward=2.0,
                      stop_loss=price * 0.97, take_profit=price * 1.06, entry_price=price)


class Flaky(PaperBroker):
    failing = False

    def get_open_orders(self, symbol: str | None = None):
        if self.failing:
            raise BrokerConnectionError("timed out")
        return super().get_open_orders(symbol)


def daily_bars(price: float, n: int = 60) -> pd.DataFrame:
    index = pd.date_range("2026-09-01", periods=n, freq="D")
    return pd.DataFrame({"open": price, "high": price * 1.01, "low": price * 0.99,
                         "close": price, "volume": 1e6}, index=index)


def test_one_failed_read_does_not_halt_trading() -> None:
    broker = Flaky(initial_capital=100_000.0)
    broker.connect()
    broker.set_price("AAPL", 100.0)
    engine = DecisionEngine(broker=broker, signal_generators={"AAPL": AlwaysLong()},
                            config=EngineConfig(min_bars_between_signals=0))
    df = daily_bars(100.0)
    engine.check_risk()

    broker.failing = True
    engine.on_bar("AAPL", df)
    assert broker.get_position("AAPL") is None       # no entry while blind

    broker.failing = False
    engine.on_bar("AAPL", df)
    assert broker.get_position("AAPL") is not None   # and trading carries on
