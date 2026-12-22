"""Strategy framework: registry, adapters, baselines, router, shadow mode, migration v3."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine, inspect, text

from tests.conftest import make_ohlcv, make_sideways_ohlcv, make_trending_ohlcv
from tests.unit.test_decision_engine import DummyBroker
from trading_ai.core.models import RiskParameters, SignalDirection, TimeFrame
from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig
from trading_ai.engine.signal_generator import GeneratorConfig, SignalGenerator
from trading_ai.strategies import (
    CompositeSignalStrategy,
    MACrossStrategy,
    RSIReversionStrategy,
    SMATrendStrategy,
    Strategy,
    StrategyConfigError,
    StrategyContext,
    StrategyMode,
    StrategyRouter,
    StrategySpec,
    TargetIntent,
    build_routers,
    default_registry,
)
from trading_ai.strategies.baselines import MACrossParams, RSIReversionParams, SMATrendParams
from trading_ai.strategies.migration import _v3_strategy_id

REPO = Path(__file__).resolve().parents[2]


def _ctx(df: pd.DataFrame, symbol: str = "T") -> StrategyContext:
    return StrategyContext(symbol=symbol, bars={TimeFrame.D1: df}, primary=TimeFrame.D1,
                           now=datetime.now(UTC))


class FixedStrategy:
    """Always says the same thing."""

    def __init__(self, direction: SignalDirection, conviction: float = 0.8,
                 symbol: str = "AAPL", name: str = "fixed") -> None:
        self.name, self.version, self.warmup_bars = name, "1", 1
        self._d, self._c, self._s = direction, conviction, symbol
        self.calls = 0

    @property
    def params(self):
        return {}

    def on_bars(self, ctx):
        self.calls += 1
        return [TargetIntent(self._s, self._d, self._c, stop=140.0, target=170.0,
                             rationale="fixed")]


class BrokenStrategy(FixedStrategy):
    def on_bars(self, ctx):
        raise RuntimeError("boom")


def _spec(sid: str, mode: str = "paper", budget: float = 1.0) -> StrategySpec:
    return StrategySpec(id=sid, kind="fixed", mode=StrategyMode(mode), capital_budget=budget)


def _df(n: int = 60, price: float = 150.0) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=n, freq="B", tz="UTC")
    return pd.DataFrame({"open": price, "high": price + 1, "low": price - 1,
                         "close": price, "volume": 1e6}, index=idx)


def _engine(router: StrategyRouter, broker: DummyBroker) -> DecisionEngine:
    return DecisionEngine(
        broker=broker, signal_generators={"AAPL": router}, risk_params=RiskParameters(),
        config=EngineConfig(paper_mode=True, trading_enabled=True, allow_short=True),
        initial_capital=100_000.0)


# ── Protocol and types ────────────────────────────────────────

def test_builtin_strategies_satisfy_protocol():
    reg = default_registry()
    for kind in reg.kinds:
        assert isinstance(reg.build(StrategySpec(id="x", kind=kind), "AAPL"), Strategy)


def test_intent_validates_conviction_and_neutral():
    with pytest.raises(ValueError):
        TargetIntent("A", SignalDirection.LONG, 1.5)
    with pytest.raises(ValueError):
        TargetIntent("A", SignalDirection.NEUTRAL, 0.5)


@pytest.mark.parametrize(("mode", "paper", "live"), [
    ("shadow", False, False), ("paper", True, False), ("live", True, True)])
def test_mode_may_trade(mode, paper, live):
    assert StrategyMode(mode).may_trade("paper") is paper
    assert StrategyMode(mode).may_trade("live") is live
    with pytest.raises(ValueError):
        StrategyMode(mode).may_trade("demo")


# ── Registry / YAML ───────────────────────────────────────────

def test_shipped_yaml_loads_and_keeps_todays_behaviour():
    specs = default_registry().load(REPO / "config" / "strategies.yaml")
    by_id = {s.id: s for s in specs}
    comp = by_id["composite"]
    # Today main.py runs the composite with min_composite_score=0.15 on paper and live.
    assert comp.enabled and comp.mode == StrategyMode.LIVE
    assert comp.params["min_composite_score"] == 0.15
    # Baselines never trade until promoted.
    assert all(s.mode == StrategyMode.SHADOW for s in specs if s.kind != "composite")


@pytest.mark.parametrize(("entry", "msg"), [
    ({"id": "a", "kind": "nope"}, "unknown kind"),
    ({"id": "a", "kind": "ma_cross", "params": {"fats": 5}}, "unknown params"),
    ({"id": "a", "kind": "ma_cross", "params": {"fast": 60, "slow": 50}}, "bad params"),
    ({"id": "a", "kind": "ma_cross", "mode": "yolo"}, "mode must be"),
    ({"id": "a", "kind": "ma_cross", "capital_budget": 1.5}, "capital_budget"),
    ({"id": "a", "kind": "ma_cross", "capital_budget": True}, "capital_budget"),
    ({"id": "a", "kind": "ma_cross", "enabled": "yes"}, "enabled"),
    ({"id": "A B", "kind": "ma_cross"}, "id must be"),
    ({"id": "a", "kind": "ma_cross", "colour": "red"}, "unknown keys"),
    ({"id": "a", "kind": "composite", "params": {"min_score": 0.1}}, "unknown params"),
])
def test_registry_rejects_bad_entries(entry, msg):
    with pytest.raises(StrategyConfigError, match=msg):
        default_registry().parse({"strategies": [entry]})


def test_registry_rejects_duplicates_and_bad_shape(tmp_path):
    reg = default_registry()
    with pytest.raises(StrategyConfigError, match="duplicate"):
        reg.parse({"strategies": [{"id": "a", "kind": "ma_cross"}] * 2})
    with pytest.raises(StrategyConfigError, match="'strategies' list"):
        reg.parse({"strategy": []})
    with pytest.raises(StrategyConfigError, match="not found"):
        reg.load(tmp_path / "missing.yaml")
    bad = tmp_path / "bad.yaml"
    bad.write_text("strategies: [\n")
    with pytest.raises(StrategyConfigError, match="invalid YAML"):
        reg.load(bad)


def test_registry_defaults_to_shadow_and_uppercases_symbols():
    (spec,) = default_registry().parse(
        {"strategies": [{"id": "a", "kind": "rsi_reversion", "symbols": ["aapl"]}]})
    assert spec.mode == StrategyMode.SHADOW
    assert spec.symbols == ("AAPL",) and spec.applies_to("AAPL") and not spec.applies_to("MSFT")


def test_register_twice_fails():
    reg = default_registry()
    with pytest.raises(ValueError):
        reg.register("ma_cross", lambda s, p: MACrossStrategy(), [])


# ── Composite adapter ─────────────────────────────────────────

def test_composite_adapter_gives_identical_signals_to_generator():
    df = make_trending_ohlcv(320, "up")
    cfg = dict(min_composite_score=0.01, enable_adaptive_weights=True)
    direct = SignalGenerator("T", config=GeneratorConfig(**cfg))
    strat = CompositeSignalStrategy(SignalGenerator("T", config=GeneratorConfig(**cfg)))
    router = StrategyRouter("T", [(StrategySpec(id="composite", kind="composite",
                                                mode=StrategyMode.LIVE), strat)])
    compared = 0
    for end in range(250, 320):
        a = direct.generate(df.iloc[:end])
        b = router.generate(df.iloc[:end])
        if a is None or not a.is_actionable:
            assert b is None
            continue
        compared += 1
        assert b is not None
        assert b.metadata.pop("strategy_id") == "composite"
        for k in ("strategy_version", "strategy_mode", "capital_budget"):
            b.metadata.pop(k)
        # everything but the random id and the wall-clock stamp is identical
        assert dataclasses.replace(b, signal_id=a.signal_id, timestamp=a.timestamp) == a
    assert compared > 0


def test_composite_params_exposed():
    strat = default_registry().build(
        StrategySpec(id="c", kind="composite", params={"min_composite_score": 0.2}), "T")
    assert strat.params["min_composite_score"] == 0.2


# ── Baselines ─────────────────────────────────────────────────

def test_ma_cross_fires_only_on_the_cross():
    strat = MACrossStrategy(MACrossParams(fast=5, slow=20))
    df = make_ohlcv(300, seed=3)
    fired = []
    for end in range(strat.warmup_bars, 300):
        for intent in strat.on_bars(_ctx(df.iloc[:end])):
            fired.append(end)
            assert intent.direction == SignalDirection.LONG     # shorts off by default
            assert intent.stop < df["close"].iloc[end - 1] < intent.target
    assert fired, "a random walk crosses at least once in 300 bars"
    # consecutive bars cannot both be crosses in the same direction
    assert all(b - a > 1 for a, b in zip(fired, fired[1:], strict=False))


def test_ma_cross_short_side_when_allowed():
    strat = MACrossStrategy(MACrossParams(fast=5, slow=20, allow_short=True))
    df = make_ohlcv(300, seed=3)
    dirs = {i.direction for end in range(strat.warmup_bars, 300)
            for i in strat.on_bars(_ctx(df.iloc[:end]))}
    assert dirs == {SignalDirection.LONG, SignalDirection.SHORT}
    short = next(i for end in range(strat.warmup_bars, 300)
                 for i in strat.on_bars(_ctx(df.iloc[:end])) if i.direction == SignalDirection.SHORT)
    assert short.target < short.stop


def test_rsi_reversion_buys_the_bounce():
    strat = RSIReversionStrategy(RSIReversionParams())
    df = make_sideways_ohlcv(400)
    intents = [i for end in range(strat.warmup_bars, 400) for i in strat.on_bars(_ctx(df.iloc[:end]))]
    assert intents and all(i.direction == SignalDirection.LONG for i in intents)
    assert all(0.5 <= i.conviction <= 1.0 and i.horizon_bars == 10 for i in intents)


def test_baselines_respect_warmup():
    df = make_ohlcv(30)
    assert MACrossStrategy().on_bars(_ctx(df)) == []
    assert RSIReversionStrategy().on_bars(_ctx(df)) == []


def test_sma_trend_is_long_only_above_its_average():
    strat = SMATrendStrategy()
    up = make_ohlcv(260)
    up["close"] = np.linspace(100, 160, 260)
    up["high"], up["low"] = up["close"] + 1, up["close"] - 1
    (intent,) = strat.on_bars(_ctx(up))
    assert intent.direction == SignalDirection.LONG and intent.conviction == 0.8
    # High-low range is 2 and daily steps are small, so the stop is 4 ATR = 8 below.
    assert intent.stop == pytest.approx(152, abs=0.1) and intent.target is None
    down = up.assign(close=up["close"].to_numpy()[::-1])
    assert strat.on_bars(_ctx(down)) == []
    assert strat.on_bars(_ctx(up.iloc[:201])) == []


def test_baseline_params_validation():
    with pytest.raises(ValueError):
        SMATrendParams(conviction=0)
    with pytest.raises(ValueError):
        RSIReversionParams(oversold=80, overbought=70)
    with pytest.raises(ValueError):
        MACrossParams(stop_atr=0)


# ── Router ────────────────────────────────────────────────────

def test_shadow_strategy_never_produces_orders():
    broker = DummyBroker()
    strat = FixedStrategy(SignalDirection.LONG)
    router = StrategyRouter("AAPL", [(_spec("s", "shadow"), strat)])
    engine = _engine(router, broker)
    assert engine.on_bar("AAPL", _df()) is None
    assert strat.calls == 1
    assert broker.submitted_orders == []
    (rec,) = router.shadow_log
    assert rec.strategy_id == "s" and rec.reason == "shadow mode"


def test_paper_strategy_is_shadowed_on_a_live_account():
    broker = DummyBroker()
    router = StrategyRouter("AAPL", [(_spec("p", "paper"), FixedStrategy(SignalDirection.LONG))],
                            account_mode="live")
    _engine(router, broker).on_bar("AAPL", _df())
    assert broker.submitted_orders == []
    assert router.shadow_log[0].reason == "paper strategy on live account"


def test_paper_strategy_trades_and_order_is_attributed():
    broker = DummyBroker()
    router = StrategyRouter("AAPL", [(_spec("p", "paper"), FixedStrategy(SignalDirection.LONG)),
                                     (_spec("s", "shadow"), FixedStrategy(SignalDirection.SHORT))])
    sig = _engine(router, broker).on_bar("AAPL", _df())
    assert sig is not None and sig.metadata["strategy_id"] == "p"
    assert sig.stop_loss == 140.0 and sig.take_profit == 170.0
    assert sig.risk_reward == pytest.approx(20 / 10)
    (order,) = broker.submitted_orders
    assert order.signal_id == sig.signal_id
    assert [r.strategy_id for r in router.shadow_log] == ["s"]


def test_netting_by_budgeted_conviction():
    long_ = FixedStrategy(SignalDirection.LONG, 0.9)
    short = FixedStrategy(SignalDirection.SHORT, 0.6)
    # long 0.9*0.5=0.45 < short 0.6*1.0=0.6 → short wins
    router = StrategyRouter("AAPL", [(_spec("l", budget=0.5), long_), (_spec("s"), short)])
    sig = router.generate(_df())
    assert sig.direction == SignalDirection.SHORT and sig.metadata["strategy_id"] == "s"
    assert [(r.strategy_id, r.reason) for r in router.shadow_log] == [("l", "outvoted")]


def test_tie_means_no_trade():
    router = StrategyRouter("AAPL", [(_spec("l"), FixedStrategy(SignalDirection.LONG, 0.7)),
                                     (_spec("s"), FixedStrategy(SignalDirection.SHORT, 0.7))])
    assert router.generate(_df()) is None
    assert len(router.shadow_log) == 2


def test_broken_strategy_is_isolated_and_wrong_symbol_ignored():
    router = StrategyRouter("AAPL", [
        (_spec("bad"), BrokenStrategy(SignalDirection.LONG)),
        (_spec("other"), FixedStrategy(SignalDirection.SHORT, symbol="MSFT")),
        (_spec("ok"), FixedStrategy(SignalDirection.LONG)),
    ])
    sig = router.generate(_df())
    assert sig is not None and sig.metadata["strategy_id"] == "ok"


def test_router_skips_strategy_until_warmed_up():
    strat = FixedStrategy(SignalDirection.LONG)
    strat.warmup_bars = 100
    router = StrategyRouter("AAPL", [(_spec("w"), strat)])
    assert router.generate(_df(60)) is None and strat.calls == 0


def test_on_shadow_hook_errors_do_not_propagate():
    seen = []

    def hook(rec):
        seen.append(rec)
        raise RuntimeError("hook down")

    router = StrategyRouter("AAPL", [(_spec("s", "shadow"), FixedStrategy(SignalDirection.LONG))],
                            on_shadow=hook)
    assert router.generate(_df()) is None and len(seen) == 1


def test_router_rejects_bad_account_mode():
    with pytest.raises(ValueError):
        StrategyRouter("AAPL", [], account_mode="demo")


def test_build_routers_from_yaml():
    reg = default_registry()
    specs = reg.parse({"strategies": [
        {"id": "comp", "kind": "composite", "mode": "live",
         "params": {"min_composite_score": 0.01}},
        {"id": "ma", "kind": "ma_cross", "mode": "shadow", "symbols": ["AAA"]},
        {"id": "off", "kind": "rsi_reversion", "enabled": False},
    ]})
    routers = build_routers(reg, specs, ["AAA", "BBB"], account_mode="paper")
    assert routers["AAA"].strategy_ids == ["comp", "ma"]
    assert routers["BBB"].strategy_ids == ["comp"]
    assert isinstance(routers["AAA"].strategy("comp"), CompositeSignalStrategy)
    with pytest.raises(KeyError):
        routers["AAA"].strategy("off")
    # generators are per symbol (adaptive state must not be shared)
    assert routers["AAA"].strategy("comp") is not routers["BBB"].strategy("comp")
    sig = routers["BBB"].generate(make_trending_ohlcv(300, "up"))
    assert sig is None or sig.metadata["strategy_id"] == "comp"


# ── Migration v3 ──────────────────────────────────────────────

def test_v3_adds_strategy_id_idempotently(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 't.db'}")
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE orders (order_id VARCHAR(64) PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE fills (fill_id VARCHAR(96) PRIMARY KEY)"))
        conn.execute(text("INSERT INTO orders VALUES ('o1')"))
        _v3_strategy_id(conn)
        _v3_strategy_id(conn)   # second run is a no-op
    insp = inspect(eng)
    for table in ("orders", "fills"):
        assert "strategy_id" in {c["name"] for c in insp.get_columns(table)}
        assert f"ix_{table}_strategy_id" in {i["name"] for i in insp.get_indexes(table)}
    with eng.connect() as conn:
        assert conn.execute(text("SELECT strategy_id FROM orders")).scalar() is None


def test_v3_on_real_trading_store_schema(tmp_path):
    from trading_ai.storage.schema import metadata

    eng = create_engine(f"sqlite:///{tmp_path / 's.db'}")
    metadata.create_all(eng)
    with eng.begin() as conn:
        _v3_strategy_id(conn)
    assert "strategy_id" in {c["name"] for c in inspect(eng).get_columns("orders")}


def test_v3_skips_missing_tables(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'e.db'}")
    with eng.begin() as conn:
        _v3_strategy_id(conn)   # no tables at all: nothing to do, no error
    assert inspect(eng).get_table_names() == []
