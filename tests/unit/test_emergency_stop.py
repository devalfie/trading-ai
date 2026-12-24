"""TRADING_EXIT_EMERGENCY_MULT: a wide stop held at the broker, the signal's stop at the close."""

from __future__ import annotations

from dataclasses import replace

import pandas as pd
import pytest

from tests.unit.test_limits import _Gen, _signal
from trading_ai.brokers.paper import PaperBroker
from trading_ai.core.models import OrderSide, Position, RiskParameters, SignalDirection, TimeFrame
from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig
from trading_ai.engine.exits import ExitConfig, ExitManager, Quote
from trading_ai.risk import policy
from trading_ai.storage import TradingStore
from trading_ai.storage.exits import ExitStore

ON = ExitConfig(emergency_mult=4)


def _bars() -> pd.DataFrame:
    return pd.DataFrame({"close": [100.0], "volume": [1e6]})


def _engine(config: ExitConfig, stop: float) -> tuple[DecisionEngine, PaperBroker]:
    broker = PaperBroker(initial_capital=100_000.0)
    broker.connect()
    broker.set_price("AAPL", 100.0)
    signal = replace(_signal(), entry_price=100.0, stop_loss=stop, take_profit=140.0,
                     risk_reward=3.0)
    eng = DecisionEngine(broker=broker, signal_generators={"AAPL": _Gen(signal)},  # type: ignore[dict-item]
                         risk_params=RiskParameters(), exits=ExitManager(config),
                         config=EngineConfig(primary_timeframe=TimeFrame.D1),
                         initial_capital=100_000.0)
    return eng, broker


@pytest.mark.parametrize("stop", [99.0, 97.0, 95.0, 90.0, 80.0])
def test_loss_at_the_wide_stop_never_exceeds_the_ceiling(stop: float) -> None:
    eng, broker = _engine(ON, stop)
    eng.on_bar("AAPL", _bars())
    (pos,) = broker.get_positions()
    lv = eng.exits.levels("AAPL")
    assert lv is not None and lv.stop_loss == pytest.approx(max(100 - (100 - stop) * 4, 5.0))
    assert lv.close_stop == pytest.approx(stop, abs=0.02)   # measured from the fill
    at_risk = pos.quantity * (100.0 - lv.stop_loss)
    assert at_risk <= policy.MAX_LOSS_AT_STOP * 100_000.0 * 1.001


def test_a_wide_stop_shrinks_the_position() -> None:
    plain, b1 = _engine(ExitConfig(), 90.0)
    wide, b2 = _engine(ON, 90.0)
    plain.on_bar("AAPL", _bars())
    wide.on_bar("AAPL", _bars())
    # 10% away at 4x is 40% away: 1% of equity then buys 25 shares of $100.
    assert b2.get_positions()[0].quantity == pytest.approx(25.0, abs=0.01)
    assert b1.get_positions()[0].quantity > b2.get_positions()[0].quantity


def test_close_stop_sells_at_the_bar_close_only() -> None:
    eng, broker = _engine(ON, 95.0)
    eng.on_bar("AAPL", _bars())
    positions = broker.get_positions()
    now = pd.Timestamp("2026-01-05 15:00", tz="UTC").to_pydatetime()
    for at in (now - pd.Timedelta(seconds=60), now):
        assert eng.exits.check_between_bars(positions, {"AAPL": Quote(90.0, at)}, now,
                                            lambda *_: None) == []
    broker.set_price("AAPL", 94.0)
    assert eng.check_exits() == ["AAPL"]
    assert broker.get_positions() == []


def test_off_by_default_and_longs_only() -> None:
    signal = replace(_signal(), entry_price=100.0, stop_loss=95.0)
    assert ExitManager().widen(signal) is signal
    short = replace(signal, direction=SignalDirection.SHORT, stop_loss=105.0)
    assert ExitManager(ON).widen(short) is short
    assert ExitManager(ON).close_stop_for(OrderSide.SELL, 100.0, 105.0) is None


def test_close_stop_survives_restart_and_split(tmp_path) -> None:
    st = TradingStore(f"sqlite:///{tmp_path / 'x.db'}")
    m1 = ExitManager(ON, ExitStore(st.engine, "paper:main"))
    m1.set_levels("AAPL", OrderSide.BUY, 100, 80, 140, close_stop=95)
    m2 = ExitManager(ON, ExitStore(st.engine, "paper:main"))
    m2.apply_split("AAPL", 2)
    lv = m2.levels("AAPL")
    assert lv is not None and lv.stop_loss == 40 and lv.close_stop == 47.5
    st.dispose()


def test_intended_stop_keeps_its_close_level(tmp_path) -> None:
    st = TradingStore(f"sqlite:///{tmp_path / 'x.db'}")
    m = ExitManager(ON, ExitStore(st.engine, "paper:main"))
    m.intend("AAPL", OrderSide.BUY, 100, 80, 140)
    m.restore([Position("AAPL", OrderSide.BUY, 1, 100.0, last_price=100.0)])
    lv = m.levels("AAPL")
    assert lv is not None and lv.close_stop == 95
    st.dispose()


def test_config_from_env() -> None:
    assert ExitConfig.from_env({}).emergency_mult == 1
    assert ExitConfig.from_env({"TRADING_EXIT_EMERGENCY_MULT": "4"}).emergency_mult == 4
    for bad in ("0.5", "11", "nan"):
        with pytest.raises(ValueError):
            ExitConfig.from_env({"TRADING_EXIT_EMERGENCY_MULT": bad})
