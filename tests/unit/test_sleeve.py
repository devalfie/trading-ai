"""The fund sleeve: off by default, inside every limit, stopped, and reported apart."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from trading_ai.analytics import performance as perf
from trading_ai.brokers.paper import PaperBroker
from trading_ai.core.models import Order, OrderSide
from trading_ai.engine.decision_engine import DecisionEngine
from trading_ai.engine.exits import Quote
from trading_ai.portfolio.sleeve import Sleeve, SleeveConfig, config_from_env
from trading_ai.risk.limits import TradingLimits
from trading_ai.runtime.calendar import MarketCalendar, NyseTable
from trading_ai.runtime.service import TradingService
from trading_ai.storage import TradeRecorder, TradingStore

NOW = datetime(2027, 1, 4, 15, tzinfo=UTC)
PRICES = {"SPY": 500.0, "AGG": 100.0}


def _bars(symbol: str) -> pd.DataFrame:
    price = PRICES[symbol]
    close = np.full(40, price)
    return pd.DataFrame(
        {"open": close, "high": close * 1.005, "low": close * 0.995, "close": close,
         "volume": np.full(40, 5_000_000.0)},
        index=pd.date_range(end=NOW - timedelta(days=1), periods=40, freq="D"))


def _broker() -> PaperBroker:
    broker = PaperBroker(100_000.0)
    broker.connect()
    return broker


def _engine(**kw: object) -> DecisionEngine:
    return DecisionEngine(_broker(), {}, initial_capital=100_000.0,
                          clock=lambda: NOW, **kw)  # type: ignore[arg-type]


def _run(sleeve: Sleeve, now: datetime = NOW, prices: dict[str, float] = PRICES) -> bool:
    return sleeve.run(now, is_open=lambda s, at: True,
                      quotes=lambda syms: {s: Quote(prices[s], now) for s in syms}, bars=_bars)


def _value(engine: DecisionEngine, symbol: str) -> float:
    pos = engine.broker.get_position(symbol)
    return 0.0 if pos is None else pos.quantity * PRICES[symbol]


def test_off_unless_switched_on() -> None:
    assert config_from_env({}) is None
    on = config_from_env({"TRADING_SLEEVE_ENABLED": "true",
                          "TRADING_SLEEVE_PCT": "0.3",
                          "TRADING_SLEEVE_FUNDS": "vusa:0.6, igls:0.4"})
    assert on is not None
    assert (on.share, dict(on.weights)) == (0.3, {"VUSA": 0.6, "IGLS": 0.4})


def test_default_per_fund_cap_still_applies_and_each_holding_has_a_stop() -> None:
    engine = _engine()
    assert _run(Sleeve(engine))
    assert _value(engine, "SPY") == pytest.approx(7_500, rel=0.01)    # wants 12%, cap 7.5%
    assert _value(engine, "AGG") == pytest.approx(7_500, rel=0.01)    # wants 8%
    for symbol, price in PRICES.items():
        level = engine.exits.levels(symbol)
        assert level is not None
        assert level.stop_loss == pytest.approx(price * 0.92)
        assert level.take_profit is None


def test_full_weights_need_the_fund_cap_raised() -> None:
    engine = _engine(max_etf_position_pct=0.12)
    assert _run(Sleeve(engine))
    assert _value(engine, "SPY") == pytest.approx(12_000, rel=0.01)
    assert _value(engine, "AGG") == pytest.approx(8_000, rel=0.01)


def test_once_a_month_and_a_stopped_fund_waits_for_the_next(tmp_path: Path) -> None:
    engine = _engine(max_etf_position_pct=0.12)
    state = tmp_path / "sleeve.json"
    assert _run(Sleeve(engine, state_path=state))
    engine.check_exits_between_bars({"SPY": Quote(455.0, NOW)}, NOW)
    engine.check_exits_between_bars({"SPY": Quote(455.0, NOW + timedelta(seconds=60))},
                                    NOW + timedelta(seconds=60))
    assert engine.broker.get_position("SPY") is None
    restarted = Sleeve(engine, state_path=state)
    assert not _run(restarted, NOW + timedelta(days=3))
    assert engine.broker.get_position("SPY") is None
    assert _run(restarted, datetime(2027, 2, 1, 15, tzinfo=UTC))
    assert engine.broker.get_position("SPY") is not None


def test_rebalance_sells_the_excess_and_raises_the_stop() -> None:
    engine = _engine(max_etf_position_pct=0.12)
    sleeve = Sleeve(engine)
    assert _run(sleeve)
    before = engine.broker.get_position("SPY").quantity  # type: ignore[union-attr]
    later = datetime(2027, 2, 1, 15, tzinfo=UTC)
    assert _run(sleeve, later, {"SPY": 600.0, "AGG": 100.0})
    assert engine.broker.get_position("SPY").quantity < before  # type: ignore[union-attr]
    assert engine.exits.levels("SPY").stop_loss == pytest.approx(552.0)  # type: ignore[union-attr]


def test_nothing_is_bought_while_paused_or_after_the_kill_switch() -> None:
    engine = _engine(max_etf_position_pct=0.12)
    sleeve = Sleeve(engine)
    engine.pause("kill switch")
    assert not _run(sleeve)
    assert engine.broker.get_positions() == []
    assert engine.trade_sleeve("SPY", 10, 500.0, 460.0, _bars("SPY")) == "paused"


def test_no_fresh_price_no_trade() -> None:
    engine = _engine()
    stale = {s: Quote(p, NOW - timedelta(hours=1)) for s, p in PRICES.items()}
    assert not Sleeve(engine).run(NOW, is_open=lambda s, at: True,
                                  quotes=lambda syms: stale, bars=_bars)
    assert engine.broker.get_positions() == []


def test_a_fund_the_signals_trade_is_left_alone() -> None:
    engine = DecisionEngine(_broker(), {"SPY": object()},  # type: ignore[dict-item]
                            initial_capital=100_000.0, clock=lambda: NOW)
    assert _run(Sleeve(engine, SleeveConfig()))
    assert engine.broker.get_position("SPY") is None
    assert engine.broker.get_position("AGG") is not None


def test_reported_apart_from_signal_trades(tmp_path: Path) -> None:
    engine = _engine(max_etf_position_pct=0.12)
    store = TradingStore(f"sqlite:///{tmp_path / 's.db'}")
    recorder = TradeRecorder(store, broker_name="paper", mode="paper", book="paper:a")
    recorder.start([], 100_000.0, event_bus=engine._bus)
    assert _run(Sleeve(engine))
    for seconds in (0, 60):   # the stop sells SPY; that order carries no strategy id
        at = NOW + timedelta(seconds=seconds)
        engine.check_exits_between_bars({"SPY": Quote(455.0, at)}, at)
    assert store.sleeve_symbols("paper:a") == {"SPY", "AGG"}
    summary = perf.performance_summary([], store.recent_trades(book="paper:a"),
                                       sleeve=store.sleeve_symbols("paper:a"))
    assert (summary["trades"], summary["sleeve_trades"]) == (0, 1)
    assert summary["sleeve_realised_pnl"] < 0


def test_the_service_runs_it_once_with_finished_daily_bars() -> None:
    class Provider:
        def get_bars(self, symbol: str, timeframe: object, start: datetime,
                     end: datetime) -> pd.DataFrame:
            minute = symbol in PRICES and end - start < timedelta(hours=1)
            if not minute:
                return _bars(symbol)
            at = pd.DatetimeIndex([end.replace(tzinfo=UTC)])
            return pd.DataFrame({"close": [PRICES[symbol]]}, index=at)

    engine = _engine()
    service = TradingService(engine, Provider(), calendar=MarketCalendar(nyse=NyseTable()),
                             clock=lambda: NOW, sleeve=Sleeve(engine))
    service.run_cycle(now=NOW)
    service.run_cycle(now=NOW)
    assert sorted(p.symbol for p in engine.broker.get_positions()) == ["AGG", "SPY"]
    assert engine.exits.levels("SPY") is not None


def test_a_refused_fund_does_not_get_a_stopped_one_bought_back(tmp_path: Path) -> None:
    engine = _engine(limits=TradingLimits(allowed_symbols=frozenset({"SPY"})))
    state = tmp_path / "sleeve.json"
    assert not _run(Sleeve(engine, state_path=state))          # AGG is refused
    assert engine.broker.get_position("SPY") is not None
    for seconds in (0, 60):
        at = NOW + timedelta(seconds=seconds)
        engine.check_exits_between_bars({"SPY": Quote(455.0, at)}, at)
    assert engine.broker.get_position("SPY") is None
    next_day = NOW + timedelta(days=1)
    assert not _run(Sleeve(engine, state_path=state), next_day, {"SPY": 455.0, "AGG": 100.0})
    assert engine.broker.get_position("SPY") is None


def test_the_kill_switch_waits_for_a_sleeve_order_and_then_sells_it() -> None:
    engine = _engine(max_etf_position_pct=0.12)
    submit, started, release = engine.broker.submit_order, threading.Event(), threading.Event()

    def slow(order: Order) -> Order:
        if order.side == OrderSide.BUY:
            started.set()
            release.wait(5)
        return submit(order)

    engine.broker.submit_order = slow  # type: ignore[method-assign]
    engine.broker.set_price("SPY", 500.0)  # type: ignore[attr-defined]
    buy = threading.Thread(target=engine.trade_sleeve,
                           args=("SPY", 10.0, 500.0, 460.0, _bars("SPY")))
    buy.start()
    assert started.wait(5)
    kill = threading.Thread(target=engine.emergency_stop, args=("test",))
    kill.start()
    kill.join(0.2)
    assert kill.is_alive()            # held until the order is in
    release.set()
    buy.join(5)
    kill.join(5)
    assert engine.broker.get_positions() == []
    assert engine.trade_sleeve("SPY", 10.0, 500.0, 460.0, _bars("SPY")) == "paused"


def test_positions_api_marks_what_the_sleeve_holds(tmp_path: Path) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from trading_ai.api.app import create_app
    from trading_ai.api.config import ApiSettings
    from trading_ai.api.history import HistorySource

    engine = _engine()
    store = TradingStore(f"sqlite:///{tmp_path / 's.db'}")
    TradeRecorder(store, broker_name="paper", mode="paper", book="paper:a").start(
        [], 100_000.0, event_bus=engine._bus)
    assert _run(Sleeve(engine))
    token = "r" * 40
    app = create_app(engine, ApiSettings(token=token), history=HistorySource(store, "paper:a"))
    client = TestClient(app, client=("127.0.0.1", 1))
    rows = client.get("/api/v1/positions", headers={"Authorization": f"Bearer {token}"}).json()
    assert {r["symbol"]: r["sleeve"] for r in rows} == {"SPY": True, "AGG": True}
