"""
Golden test: ``TradingService.run_cycle()`` gives exactly the orders the old
``trading-ai run`` loop gave, on the same synthetic tape.

``legacy_cycle`` is the body of the ``while True`` loop in ``main.run`` as it
was before the service existed (PR 40, main 8593213), with the printing
removed. Keep it frozen: it is the reference, not code to maintain.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pandas as pd
import pytest

from trading_ai.brokers.paper import PaperBroker, SlippageModel
from trading_ai.core.events import EventBus
from trading_ai.core.models import RiskParameters, TimeFrame
from trading_ai.data.providers.synthetic_provider import SyntheticProvider
from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig
from trading_ai.engine.signal_generator import GeneratorConfig, SignalGenerator
from trading_ai.runtime.calendar import AlwaysOpen
from trading_ai.runtime.service import ServiceConfig, TradingService
from trading_ai.storage import TradeRecorder, TradingStore

SYMBOLS = ["AAPL", "MSFT", "BTC-USD"]
TF = TimeFrame.H1
WARMUP, CYCLES = 220, 50
T0 = datetime(2026, 6, 1, tzinfo=UTC)


class Tape:
    """Replays a fixed history: cycle i sees the first WARMUP + i bars."""

    def __init__(self) -> None:
        src = SyntheticProvider(annual_vol=0.6)
        end = T0 + timedelta(hours=WARMUP + CYCLES)
        self.full = {s: src.get_bars(s, TF, start=T0, end=end) for s in SYMBOLS}
        self.cycle = 0

    def get_bars(self, symbol: str, tf: TimeFrame, start: Any = None, end: Any = None) -> pd.DataFrame:
        return self.full[symbol].iloc[: WARMUP + self.cycle].copy()

    def now(self) -> datetime:
        return self.full[SYMBOLS[0]].index[WARMUP + self.cycle - 1].to_pydatetime() \
            + timedelta(seconds=30)


def build(tmp_path: Any, name: str) -> tuple[DecisionEngine, PaperBroker, TradeRecorder]:
    # Zero slippage: the paper broker's slippage is random, the engine is not.
    broker = PaperBroker(initial_capital=100_000.0, slippage=SlippageModel(max_bps=0.0))
    broker.connect()
    bus = EventBus()
    store = TradingStore(f"sqlite:///{tmp_path / name}.db")
    recorder = TradeRecorder(store, broker_name="paper", mode="paper", book=f"paper:{name}")
    recorder.start(SYMBOLS, 100_000.0, bus)
    gens = {s: SignalGenerator(s, config=GeneratorConfig(min_composite_score=0.01))
            for s in SYMBOLS}
    engine = DecisionEngine(
        broker=broker, signal_generators=gens, risk_params=RiskParameters(), event_bus=bus,
        config=EngineConfig(paper_mode=True, trading_enabled=True, allow_short=True,
                            primary_timeframe=TF, min_bars_between_signals=0,
                            max_signals_per_day=10_000),
        initial_capital=100_000.0,
    )
    return engine, broker, recorder


def legacy_cycle(engine: DecisionEngine, broker: Any, provider: Any, recorder: Any,
                 symbol_list: list[str], tf: TimeFrame, interval: int) -> None:
    """Frozen copy of the old run loop body (funding/matcher are None here)."""
    funding_service = None
    matcher = None
    engine.heartbeat(max_age_seconds=interval * 3 + 300)
    for sym in symbol_list:
        try:
            max_history_days = 60 if tf in (TimeFrame.M5, TimeFrame.M15, TimeFrame.M30, TimeFrame.H1) else 365
            end = datetime.utcnow()  # noqa: DTZ003 - frozen legacy code
            start = end - timedelta(days=max_history_days)
            df = provider.get_bars(sym, tf, start=start, end=end)
            if df.empty:
                continue
            if hasattr(broker, "set_price"):
                broker.set_price(sym, float(df["close"].iloc[-1]))
            engine.on_bar(sym, df)
        except Exception:
            pass
    engine.check_exits()
    if recorder is not None:
        recorder.sync(broker)
        if funding_service is not None:
            funding_service.refresh()
        if matcher is not None:
            matcher.run_once()
        engine.reconcile()
    engine.check_risk()


def fills(broker: PaperBroker) -> list[tuple[str, str, float, float]]:
    return [(f.symbol, f.side.value, round(f.quantity, 8), round(f.price, 6))
            for f in broker.fills]


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_run_cycle_matches_legacy_loop(tmp_path: Any) -> None:
    tape_old, tape_new = Tape(), Tape()
    old_engine, old_broker, old_rec = build(tmp_path, "old")
    new_engine, new_broker, new_rec = build(tmp_path, "new")
    service = TradingService(new_engine, tape_new, recorder=new_rec, calendar=AlwaysOpen(),
                             config=ServiceConfig(timeframe=TF, fetch_deadline=None,
                                                  closed_bars_only=False))  # tape bars: complete

    for i in range(1, CYCLES + 1):
        tape_old.cycle = tape_new.cycle = i
        legacy_cycle(old_engine, old_broker, tape_old, old_rec, SYMBOLS, TF, TF.seconds)
        report = service.run_cycle(now=tape_new.now())
        assert all(r.status in ("signal", "no signal") for r in report.results), report
        assert fills(new_broker) == fills(old_broker), f"diverged at cycle {i}"

    n = len(fills(old_broker))
    assert n >= 5, "tape too quiet to prove anything"
    assert new_broker.get_account().equity == pytest.approx(old_broker.get_account().equity)
    assert new_rec.store.engine is not old_rec.store.engine
