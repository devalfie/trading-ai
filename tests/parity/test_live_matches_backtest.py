"""
What the laptop runs must be what was tested.

Two checks, both against the builder every scoreboard number comes from
(``research.arena.engine``):

* wiring: ``trading-ai run`` with no options builds the same engine, on the
  same timeframe, and hands it the same amount of history;
* behaviour: the live loop, with its real settings (finished bars only, its own
  history window, stop checks between bars), sends the same orders on the same
  daily prices as the replay.

``test_sim_parity`` covers the replay against the plain loop; it turns those
live settings off, which is how they were able to drift apart.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest
from click.testing import CliRunner

from tests.conftest import make_ohlcv
from trading_ai.brokers.paper import CommissionModel
from trading_ai.core.models import TimeFrame
from trading_ai.research.arena import engine as arena
from trading_ai.research.arena.candidates import BUILTINS
from trading_ai.runtime.calendar import MarketCalendar
from trading_ai.runtime.service import ServiceConfig, TradingService
from trading_ai.sim import FixedSlippage, SimBroker, SimClock, SimRunner
from trading_ai.sim.runner import OrderRecord

SYMBOLS = ["AAPL", "MSFT"]
BARS = 620
WARMUP = 440          # past MAX_HISTORY, so the history window matters
CAPITAL = arena.CAPITAL


# ── wiring ───────────────────────────────────────────────────

def _live_service(monkeypatch, tmp_path) -> TradingService:
    """The service ``trading-ai run`` builds, caught just before it starts looping."""
    import os

    from trading_ai.main import cli

    for name in list(os.environ):
        if name.startswith(("TRADING_", "ALPACA_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("TRADING_AI_DATA_PROVIDER", "synthetic")
    monkeypatch.setenv("TRADING_AI_STRATEGIES_FILE",
                       str(Path(__file__).parents[2] / "config" / "strategies.yaml"))
    monkeypatch.chdir(tmp_path)
    built: list[TradingService] = []
    monkeypatch.setattr(TradingService, "run_forever", lambda self: built.append(self))
    result = CliRunner().invoke(cli, ["run", "--db", f"sqlite:///{tmp_path / 't.db'}"])
    assert built, result.output
    built[0].close()
    return built[0]


def _wiring(engine) -> dict:
    config = engine._config
    routers = engine._generators
    return {
        "timeframe": config.primary_timeframe,
        "allow_short": config.allow_short,
        "close_on_reversal": config.close_on_reversal,
        "paper": config.paper_mode,
        "risk": engine._risk.params,
        "limits": engine.limits,
        "exits": engine.exits.config,
        "overlay": engine._overlay,
        "max_etf": engine._risk._etf_pct,
        "strategies": {sym: [(sid, r.strategy(sid).__class__.__name__)
                             for sid in r.strategy_ids] for sym, r in routers.items()},
    }


def test_run_with_no_options_builds_the_tested_engine(monkeypatch, tmp_path):
    service = _live_service(monkeypatch, tmp_path)
    broker = SimBroker(CAPITAL)
    tested = arena.engine_factory(SYMBOLS, BUILTINS["champion"].resolved_strategies())(
        broker, lambda: datetime.now(UTC))

    assert service.symbols == SYMBOLS
    assert service.config.timeframe is TimeFrame.D1
    assert service.config.bar_limit() == arena.MAX_HISTORY
    assert _wiring(service.engine) == _wiring(tested)


# ── behaviour ────────────────────────────────────────────────

def _sessions(n: int) -> pd.DatetimeIndex:
    calendar, day, out = MarketCalendar(), datetime(2023, 1, 1).date(), []
    while len(out) < n:
        if calendar.session_on(day) is not None:
            out.append(pd.Timestamp(day, tz="UTC"))
        day += timedelta(days=1)
    return pd.DatetimeIndex(out)


@pytest.fixture(scope="module")
def tape() -> dict[str, pd.DataFrame]:
    index = _sessions(BARS)
    out = {}
    for sym, seed in zip(SYMBOLS, (7, 11), strict=True):
        df = make_ohlcv(BARS, seed=seed, volatility=0.022, trend=0.0008)
        df.index = index
        out[sym] = df
    return out


def _factory(seen: list | None = None):
    build = arena.engine_factory(SYMBOLS, BUILTINS["champion"].resolved_strategies())

    def factory(broker, clock):
        engine = build(broker, clock)
        if seen is not None:
            on_bar = engine.on_bar

            def spy(symbol, df):
                seen.append((symbol, df.index[-1].date(), len(df)))
                return on_bar(symbol, df)

            engine.on_bar = spy
        return engine

    return factory


def _costs():
    return CommissionModel(pct_fee=0.0005), FixedSlippage(bps=2.0)


class _Market:
    """Daily bars up to now, plus the 1-minute price the stop check asks for."""

    def __init__(self, tape, clock):
        self.tape, self.clock, self.tick = tape, clock, {}

    def get_bars(self, symbol, timeframe=None, start=None, end=None, limit=None):
        if timeframe is TimeFrame.M1:
            at = pd.Timestamp(self.clock.now())
            return pd.DataFrame({"close": [self.tick[symbol]]}, index=[at])
        return self.tape[symbol].loc[pd.Timestamp(start, tz="UTC"):pd.Timestamp(end, tz="UTC")]


def _traded(engine, symbol: str, bar: pd.Series, column: str) -> float:
    """
    The quote the once-a-minute check sees. A real price passes through a level
    on its way to the day's low or high, so the first quote past it is about the
    level itself, not the extreme. (A gap shows up in the opening quote.)
    """
    levels = engine.exits.levels(symbol)
    price = float(bar[column])
    if levels is not None and column == "low" and levels.stop_loss is not None:
        return max(price, min(levels.stop_loss, float(bar["open"])))
    if levels is not None and column == "high" and levels.take_profit is not None:
        return min(price, max(levels.take_profit, float(bar["open"])))
    return price


def _live_loop(tape, seen) -> tuple[list[OrderRecord], int]:
    """The live loop day by day: stop checks during the session, then the cycle."""
    calendar = MarketCalendar()
    index = tape[SYMBOLS[0]].index
    clock = SimClock(index[0])
    orders: list[OrderRecord] = []
    commission, slippage = _costs()
    broker = SimBroker(CAPITAL, commission, slippage, clock=clock.now,
                       on_submit=lambda o: orders.append(OrderRecord.from_order(o, clock.now())))
    broker.connect()
    market = _Market(tape, clock)
    engine = _factory(seen)(broker, clock.now)
    service = TradingService(engine, market, clock=clock.now, monotonic=lambda: 0.0,
                             config=ServiceConfig(timeframe=TimeFrame.D1, fetch_deadline=None))
    between = 0
    for ts in index[WARMUP:]:
        session = calendar.session_on(ts.date())
        # A session's prices in the order open, low, high, close; each seen twice.
        for hour, column in enumerate(("open", "low", "high", "close")):
            market.tick = {s: _traded(engine, s, tape[s].loc[ts], column) for s in SYMBOLS}
            for minute in (0, 1):
                clock.set(pd.Timestamp(session.open + timedelta(hours=hour, minutes=minute)))
                between += len(service.check_exits_between_bars())
        clock.set(pd.Timestamp(session.close - timedelta(minutes=10)))
        report = service.run_cycle(SYMBOLS, now=clock.now())
        assert {r.status for r in report.results} <= {"signal", "no signal"}
    return orders, between


def _key(o: OrderRecord) -> tuple:
    return (o.time.date(), o.symbol, o.side, o.quantity, o.status)


def test_live_loop_sends_the_replay_s_orders(tape):
    live_seen: list = []
    sim_seen: list = []
    live, between = _live_loop(tape, live_seen)
    commission, slippage = _costs()
    sim = SimRunner(_factory(sim_seen), initial_capital=CAPITAL, commission=commission,
                    slippage=slippage, warmup_bars=WARMUP,
                    max_history=arena.MAX_HISTORY).run(tape)

    assert not sim.errors
    assert between >= 1, "the tape should hit a stop or target during a session"
    assert live_seen == sim_seen
    assert [_key(o) for o in live] == [_key(o) for o in sim.orders]
    assert [o.price for o in live] == pytest.approx([o.price for o in sim.orders])
