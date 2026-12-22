"""Protective stop-loss / take-profit enforcement."""

from __future__ import annotations

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from tests.unit.test_limits import _engine
from trading_ai.api.app import create_app
from trading_ai.api.config import ApiSettings
from trading_ai.core.models import OrderSide, Position
from trading_ai.engine.exits import ExitConfig, ExitLevels, ExitManager
from trading_ai.storage import TradingStore
from trading_ai.storage.exits import ExitStore


def _pos(sym: str = "AAPL", side: OrderSide = OrderSide.BUY, qty: float = 10,
         entry: float = 100.0, last: float = 100.0) -> Position:
    return Position(sym, side, qty, entry, last_price=last)


def _run(mgr: ExitManager, positions: list[Position], price: float) -> list[str]:
    closed: list[str] = []
    mgr.check(positions, lambda s: price, lambda s, r: closed.append(s))
    return closed


def test_long_stop_and_target() -> None:
    m = ExitManager()
    m.set_levels("AAPL", OrderSide.BUY, 100, stop_loss=95, take_profit=110)
    assert _run(m, [_pos()], 99) == []
    assert _run(m, [_pos()], 95) == ["AAPL"]
    assert _run(m, [_pos()], 111) == ["AAPL"]


def test_short_stop_and_target() -> None:
    m = ExitManager()
    m.set_levels("TSLA", OrderSide.SELL, 100, stop_loss=105, take_profit=90)
    p = [_pos("TSLA", OrderSide.SELL)]
    assert _run(m, p, 101) == []
    assert _run(m, p, 105.5) == ["TSLA"]
    assert _run(m, p, 89) == ["TSLA"]


def test_trailing_stop_ratchets_and_never_loosens() -> None:
    m = ExitManager(ExitConfig(trailing_pct=0.05))
    m.set_levels("AAPL", OrderSide.BUY, 100, stop_loss=90, take_profit=None)
    _run(m, [_pos()], 120)                     # best 120 → trail stop 114
    assert m.levels("AAPL").effective_stop() == pytest.approx(114)  # type: ignore[union-attr]
    _run(m, [_pos()], 116)                     # lower price doesn't loosen it
    assert m.levels("AAPL").effective_stop() == pytest.approx(114)  # type: ignore[union-attr]
    assert _run(m, [_pos()], 113.9) == ["AAPL"]


def test_levels_dropped_when_position_gone_or_flipped() -> None:
    m = ExitManager()
    m.set_levels("AAPL", OrderSide.BUY, 100, 95, 110)
    _run(m, [], 100)
    assert m.levels("AAPL") is None
    m.set_levels("AAPL", OrderSide.BUY, 100, 95, 110)
    assert _run(m, [_pos(side=OrderSide.SELL)], 200) == []   # flipped short: no stale exit
    assert m.levels("AAPL") is None


def test_default_stop_only_when_configured() -> None:
    assert _run(ExitManager(), [_pos(entry=100)], 50) == []
    m = ExitManager(ExitConfig(default_stop_pct=0.1))
    assert _run(m, [_pos(entry=100)], 91) == []
    assert _run(m, [_pos(entry=100)], 89.9) == ["AAPL"]


def test_config_from_env() -> None:
    c = ExitConfig.from_env({"TRADING_EXIT_TRAILING_PCT": "0.04"})
    assert c.trailing_pct == 0.04 and c.default_stop_pct is None
    with pytest.raises(ValueError):
        ExitConfig.from_env({"TRADING_EXIT_DEFAULT_STOP_PCT": "5"})


def test_effective_stop_picks_tighter() -> None:
    lv = ExitLevels("buy", stop_loss=95, trail_pct=0.1, best_price=100)
    assert lv.effective_stop() == 95          # trail 90 is looser
    lv.best_price = 120
    assert lv.effective_stop() == pytest.approx(108)


def test_levels_survive_restart(tmp_path) -> None:
    st = TradingStore(f"sqlite:///{tmp_path / 'x.db'}")
    m1 = ExitManager(ExitConfig(trailing_pct=0.05), ExitStore(st.engine, "paper:main"))
    m1.set_levels("AAPL", OrderSide.BUY, 100, 95, 110)
    _run(m1, [_pos()], 104)
    m2 = ExitManager(store=ExitStore(st.engine, "paper:main"))
    lv = m2.levels("AAPL")
    assert lv.stop_loss == 95 and lv.take_profit == 110 and lv.best_price == 104  # type: ignore[union-attr]
    assert ExitManager(store=ExitStore(st.engine, "other")).levels("AAPL") is None
    _run(m2, [], 100)
    assert ExitManager(store=ExitStore(st.engine, "paper:main")).levels("AAPL") is None
    st.dispose()


# ── engine integration ──────────────────────────────────────

def test_engine_attaches_levels_and_closes_on_stop() -> None:
    eng, broker = _engine()
    eng.on_bar("AAPL", pd.DataFrame({"close": [100.0], "volume": [1e6]}))
    lv = eng.exits.levels("AAPL")
    assert lv is not None and lv.take_profit is not None and lv.take_profit > 100
    stop = lv.effective_stop()
    assert stop is None or stop < 100
    # Push price through the target: the engine closes it, even while paused.
    eng.pause("test")
    broker.set_price("AAPL", lv.take_profit + 1)
    assert eng.check_exits() == ["AAPL"]
    assert broker.get_positions() == []
    assert any(a.kind == "exit" for a in eng.activity.recent())


def test_positions_endpoint_shows_enforced_levels() -> None:
    eng, broker = _engine()
    eng.exits.set_levels("AAPL", OrderSide.BUY, 100, 93.5, 113.0)
    broker.submit_order(__import__("trading_ai.core.models", fromlist=["Order"]).Order(
        "AAPL", OrderSide.BUY, 1))
    c = TestClient(create_app(eng, ApiSettings(token="r" * 40)), client=("127.0.0.1", 1))
    (p,) = c.get("/api/v1/positions", headers={"Authorization": "Bearer " + "r" * 40}).json()
    assert p["stop_loss"] == 93.5 and p["take_profit"] == 113.0
