"""
tests/unit/test_limits.py
=========================
Hard pre-trade limits, circuit breaker, kill switch and their API endpoints.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from trading_ai.api.app import create_app
from trading_ai.api.config import ApiSettings
from trading_ai.brokers.paper import PaperBroker
from trading_ai.core.models import (
    MarketRegime,
    Order,
    OrderSide,
    OrderType,
    PortfolioSnapshot,
    Position,
    RiskParameters,
    Signal,
    SignalDirection,
    TimeFrame,
)
from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig
from trading_ai.risk.limits import CircuitBreaker, PreTradeGate, TradingLimits

READ = "r" * 40
CONTROL = "c" * 40


def _snap(equity: float = 100_000.0, positions: tuple[Position, ...] = ()) -> PortfolioSnapshot:
    return PortfolioSnapshot(
        timestamp=datetime.now(UTC), cash=equity, equity=equity,
        positions=positions, open_orders=(), total_pnl=0.0, daily_pnl=0.0,
        weekly_pnl=0.0, max_drawdown=0.0, current_drawdown=0.0,
    )


def _pos(symbol: str, qty: float, price: float, side: OrderSide = OrderSide.BUY) -> Position:
    return Position(symbol=symbol, side=side, quantity=qty, avg_entry_price=price, last_price=price)


def _buy(qty: float, symbol: str = "AAPL", **kw: object) -> Order:
    return Order(symbol=symbol, side=OrderSide.BUY, quantity=qty, **kw)  # type: ignore[arg-type]


def _sell(qty: float, symbol: str = "AAPL") -> Order:
    return Order(symbol=symbol, side=OrderSide.SELL, quantity=qty)


# ── limits from env ─────────────────────────────────────────

def test_limits_from_env() -> None:
    lim = TradingLimits.from_env({
        "TRADING_LIMIT_MAX_ORDER_VALUE": "5000",
        "TRADING_LIMIT_MAX_ORDERS_PER_MINUTE": "3",
        "TRADING_LIMIT_ALLOWED_SYMBOLS": "aapl, msft",
        "TRADING_LIMIT_PRICE_BAND_PCT": "",
    })
    assert lim.max_order_value == 5000
    assert lim.max_orders_per_minute == 3
    assert lim.allowed_symbols == frozenset({"AAPL", "MSFT"})
    assert lim.price_band_pct == TradingLimits().price_band_pct


def test_limits_reject_nonsense() -> None:
    with pytest.raises(ValueError):
        TradingLimits(max_order_value=0)
    with pytest.raises(ValueError):
        TradingLimits(max_orders_per_day=0)


# ── pre-trade gate ──────────────────────────────────────────

def test_gate_allows_normal_order() -> None:
    gate = PreTradeGate(TradingLimits())
    assert gate.check(_buy(10), 100.0, _snap()).allowed


def test_gate_blocks_large_order() -> None:
    gate = PreTradeGate(TradingLimits(max_order_value=1_000))
    d = gate.check(_buy(20), 100.0, _snap())
    assert not d.allowed and d.check == "max_order_value"
    assert gate.rejections()[0].check == "max_order_value"


def test_gate_blocks_position_growth() -> None:
    gate = PreTradeGate(TradingLimits(max_position_value=10_000))
    snap = _snap(positions=(_pos("AAPL", 90, 100.0),))
    d = gate.check(_buy(20), 100.0, snap)
    assert not d.allowed and d.check == "max_position_value"


def test_gate_blocks_gross_exposure() -> None:
    gate = PreTradeGate(TradingLimits(max_gross_exposure=0.5))
    snap = _snap(positions=(_pos("MSFT", 450, 100.0),))
    d = gate.check(_buy(100), 100.0, snap)
    assert not d.allowed and d.check == "max_gross_exposure"


def test_gate_symbol_allow_list() -> None:
    gate = PreTradeGate(TradingLimits(allowed_symbols=frozenset({"MSFT"})))
    assert gate.check(_buy(1), 100.0, _snap()).check == "symbol_allow_list"


def test_gate_price_band() -> None:
    gate = PreTradeGate(TradingLimits(price_band_pct=0.05))
    order = _buy(1, order_type=OrderType.LIMIT, limit_price=120.0)
    assert gate.check(order, 100.0, _snap()).check == "price_band"


def test_gate_needs_a_price() -> None:
    gate = PreTradeGate(TradingLimits())
    assert gate.check(_buy(1), None, _snap()).check == "no_price"


def test_gate_always_allows_reducing_position() -> None:
    # Even with absurdly tight limits, closing a long must go through.
    gate = PreTradeGate(TradingLimits(max_order_value=1, max_position_value=1,
                                      allowed_symbols=frozenset({"NONE"})))
    snap = _snap(positions=(_pos("AAPL", 100, 100.0),))
    assert gate.check(_sell(100), 100.0, snap).allowed
    assert gate.check(_sell(40), 100.0, snap).allowed
    # ...but flipping through zero into a short is new risk.
    assert not gate.check(_sell(150), 100.0, snap).allowed


def test_gate_reducing_short() -> None:
    gate = PreTradeGate(TradingLimits(max_order_value=1))
    snap = _snap(positions=(_pos("AAPL", 50, 100.0, side=OrderSide.SELL),))
    assert gate.check(_buy(50), 100.0, snap).allowed


def test_gate_rate_limits() -> None:
    now = [0.0]
    gate = PreTradeGate(TradingLimits(max_orders_per_minute=2, max_orders_per_day=3),
                        clock=lambda: now[0], today=lambda: date(2026, 12, 21))
    for _ in range(2):
        assert gate.check(_buy(1), 100.0, _snap()).allowed
        gate.record_submission()
    assert gate.check(_buy(1), 100.0, _snap()).check == "orders_per_minute"
    now[0] = 61.0
    assert gate.check(_buy(1), 100.0, _snap()).allowed
    gate.record_submission()
    now[0] = 200.0
    assert gate.check(_buy(1), 100.0, _snap()).check == "orders_per_day"
    assert gate.usage() == {"orders_last_minute": 0, "orders_today": 3}


def test_gate_daily_count_resets() -> None:
    day = [date(2026, 12, 21)]
    gate = PreTradeGate(TradingLimits(max_orders_per_day=1), today=lambda: day[0])
    gate.record_submission()
    assert not gate.check(_buy(1), 100.0, _snap()).allowed
    day[0] = date(2026, 12, 22)
    assert gate.check(_buy(1), 100.0, _snap()).allowed


# ── circuit breaker ─────────────────────────────────────────

def test_breaker_trips_on_daily_loss_and_latches() -> None:
    br = CircuitBreaker(TradingLimits(daily_loss_limit_pct=0.03), today=lambda: date(2026, 12, 21))
    assert br.update(100_000) is None
    assert br.update(98_000) is None
    reason = br.update(96_900)
    assert reason and "daily loss" in reason
    assert br.tripped
    assert br.update(100_000) is None and br.tripped   # recovery doesn't un-latch
    br.reset(96_900)
    assert not br.tripped
    assert br.update(96_000) is None                    # re-based at 96,900


def test_breaker_trips_on_drawdown_across_days() -> None:
    day = [date(2026, 12, 21)]
    br = CircuitBreaker(TradingLimits(max_drawdown_pct=0.10),
                        today=lambda: day[0])
    br.update(100_000)
    for i, eq in enumerate((97_500, 95_000, 92_500), start=22):
        day[0] = date(2026, 12, i)
        assert br.update(eq) is None
    day[0] = date(2026, 12, 25)
    assert "drawdown" in (br.update(89_900) or "")


def test_breaker_counts_an_overnight_gap_towards_the_new_day() -> None:
    day = [date(2026, 12, 21)]
    br = CircuitBreaker(TradingLimits(daily_loss_limit_pct=0.03), today=lambda: day[0])
    br.update(100_000)
    day[0] = date(2026, 12, 22)
    assert "daily loss" in (br.update(96_500) or "")     # first reading of the day: -3.5%


def test_breaker_new_day_after_flow_or_resume_is_not_a_loss() -> None:
    day = [date(2026, 12, 21)]
    br = CircuitBreaker(TradingLimits(daily_loss_limit_pct=0.03), today=lambda: day[0])
    br.update(100_000)
    day[0] = date(2026, 12, 22)
    br.record_flow(-20_000)                              # settled before the first reading
    assert br.update(80_000) is None
    br.reset(70_000)                                     # Resume accepts losses so far
    day[0] = date(2026, 12, 23)
    assert br.update(70_000) is None


def test_breaker_ignores_zero_equity() -> None:
    br = CircuitBreaker(TradingLimits())
    br.update(100_000)
    assert br.update(0) is None and not br.tripped


# ── engine integration ──────────────────────────────────────

class _Gen:
    def __init__(self, sig: Signal) -> None:
        self.sig = sig

    def generate(self, df_primary: pd.DataFrame) -> Signal:
        return self.sig


def _signal() -> Signal:
    return Signal(symbol="AAPL", direction=SignalDirection.LONG, confidence=0.8,
                  components=(), regime=MarketRegime.TRENDING_BULL,
                  timestamp=datetime.now(UTC), entry_price=100.0)


def _engine(limits: TradingLimits | None = None) -> tuple[DecisionEngine, PaperBroker]:
    broker = PaperBroker(initial_capital=100_000.0)
    broker.connect()
    broker.set_price("AAPL", 100.0)
    eng = DecisionEngine(broker=broker, signal_generators={"AAPL": _Gen(_signal())},  # type: ignore[dict-item]
                         risk_params=RiskParameters(),
                         config=EngineConfig(primary_timeframe=TimeFrame.D1),
                         initial_capital=100_000.0, limits=limits)
    return eng, broker


def test_engine_gate_blocks_oversized_order() -> None:
    eng, broker = _engine(TradingLimits(max_order_value=10.0))
    eng.on_bar("AAPL", pd.DataFrame({"close": [100.0], "volume": [1e6]}))
    assert broker.get_positions() == []
    assert eng.gate.rejections()[0].check == "max_order_value"


def test_engine_submits_within_limits() -> None:
    eng, broker = _engine()
    eng.on_bar("AAPL", pd.DataFrame({"close": [100.0], "volume": [1e6]}))
    assert len(broker.get_positions()) == 1
    assert eng.gate.usage()["orders_today"] == 1


def test_engine_breaker_pauses_and_resume_rebases() -> None:
    eng, broker = _engine(TradingLimits(daily_loss_limit_pct=0.01))
    eng.on_bar("AAPL", pd.DataFrame({"close": [100.0], "volume": [1e6]}))
    assert eng.check_risk() is None
    broker.set_price("AAPL", 50.0)          # big loss on the open position
    assert eng.check_risk()
    assert eng.is_paused and "circuit breaker" in (eng.pause_reason or "")
    eng.resume()
    assert not eng.is_paused and not eng.breaker.tripped
    assert eng.check_risk() is None


def test_engine_kill_flattens_and_halts() -> None:
    eng, broker = _engine()
    eng.on_bar("AAPL", pd.DataFrame({"close": [100.0], "volume": [1e6]}))
    assert broker.get_positions()
    eng.kill("test")
    assert broker.get_positions() == []
    assert eng.is_paused and eng.risk_halted
    eng.resume()
    assert not eng.is_paused and not eng.risk_halted


# ── API ─────────────────────────────────────────────────────

def _client(eng: DecisionEngine) -> TestClient:
    return TestClient(create_app(eng, ApiSettings(token=READ, control_token=CONTROL)),
                      client=("127.0.0.1", 50000))


def test_api_risk_endpoint() -> None:
    eng, _ = _engine(TradingLimits(max_order_value=10.0))
    eng.on_bar("AAPL", pd.DataFrame({"close": [100.0], "volume": [1e6]}))
    r = _client(eng).get("/api/v1/risk", headers={"Authorization": f"Bearer {READ}"})
    assert r.status_code == 200
    body = r.json()
    assert body["limits"]["max_order_value"] == 10.0
    assert body["circuit_breaker"]["tripped"] is False
    assert body["recent_rejections"][0]["check"] == "max_order_value"
    assert body["as_of"].endswith("Z")


def test_api_kill_requires_control_token_and_confirm() -> None:
    eng, broker = _engine()
    eng.on_bar("AAPL", pd.DataFrame({"close": [100.0], "volume": [1e6]}))
    c = _client(eng)
    body = {"confirm": "KILL", "reason": "phone"}
    assert c.post("/api/v1/control/kill", json=body,
                  headers={"Authorization": f"Bearer {READ}"}).status_code == 403
    assert c.post("/api/v1/control/kill", json={"confirm": "yes"},
                  headers={"Authorization": f"Bearer {CONTROL}"}).status_code == 400
    assert broker.get_positions()
    r = c.post("/api/v1/control/kill", json=body, headers={"Authorization": f"Bearer {CONTROL}"})
    assert r.status_code == 200 and r.json()["paused"] is True
    assert broker.get_positions() == []
