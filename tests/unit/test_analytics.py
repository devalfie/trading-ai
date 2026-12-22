"""Performance analytics, activity feed and the v1.1 analytics endpoints."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from tests.unit.test_limits import _engine
from trading_ai.analytics import performance as perf
from trading_ai.analytics.performance import Flow
from trading_ai.api.app import create_app
from trading_ai.api.config import ApiSettings
from trading_ai.api.history import HistorySource
from trading_ai.core.events import EventBus, OrderEvent
from trading_ai.core.models import Order, OrderSide, Position
from trading_ai.engine.activity import ActivityLog
from trading_ai.risk.limits import TradingLimits
from trading_ai.storage import TradeRecorder, TradingStore

READ = "r" * 40
D0 = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)


def _bal(day: int, equity: float, hour: int = 0) -> dict:
    return {"timestamp": D0 + timedelta(days=day, hours=hour), "equity": equity, "cash": equity}


def _trade(day: int, pnl: float) -> dict:
    return {"exit_time": D0 + timedelta(days=day), "net_pnl": pnl}


# ── pure analytics ──────────────────────────────────────────

def test_equity_curve_thins_and_keeps_ends() -> None:
    rows = [_bal(0, 100 + i, hour=i) for i in range(1000)]
    pts = perf.equity_curve(rows, max_points=50)
    assert len(pts) == 50
    assert pts[0]["equity"] == 100 and pts[-1]["equity"] == 1099
    assert pts == sorted(pts, key=lambda p: p["t"])


def test_daily_pnl_chains_days_and_removes_flows() -> None:
    rows = [_bal(0, 100_000), _bal(0, 101_000, 5), _bal(1, 111_500), _bal(2, 108_000)]
    flows = [Flow(D0 + timedelta(days=1, hours=1), 10_000.0)]   # deposit, not profit
    days = perf.daily_pnl(rows, [_trade(1, 300.0), _trade(1, -50.0)], flows)
    assert [d["pnl"] for d in days] == pytest.approx([1_000, 500, -3_500])
    assert days[1]["net_flows"] == 10_000 and days[1]["trades"] == 2
    assert days[1]["realised_pnl"] == pytest.approx(250.0)
    assert days[1]["pnl_pct"] == pytest.approx(500 / 111_000)


def test_summary_stats() -> None:
    rows = [_bal(i, e) for i, e in enumerate([100, 110, 99, 105, 120, 118, 125])]
    trades = [_trade(1, 10), _trade(2, -5), _trade(3, 20), _trade(4, -5)]
    s = perf.performance_summary(rows, trades)
    assert s["trades"] == 4 and s["win_rate"] == 0.5
    assert s["profit_factor"] == pytest.approx(3.0)
    assert s["expectancy"] == pytest.approx(5.0)
    assert s["max_drawdown"] == pytest.approx(0.1)
    assert s["total_pnl"] == pytest.approx(25)
    assert s["sharpe"] is not None and s["sortino"] is not None


def test_withdrawal_is_not_a_drawdown() -> None:
    rows = [_bal(0, 100_000), _bal(1, 50_000)]
    s = perf.performance_summary(rows, [], [Flow(D0 + timedelta(days=1), -50_000.0)])
    assert s["max_drawdown"] == 0.0 and s["total_pnl"] == pytest.approx(0.0)


def test_empty_history_is_safe() -> None:
    s = perf.performance_summary([], [])
    assert s["trades"] == 0 and s["sharpe"] is None and s["start_equity"] is None


def test_exposure_by_symbol() -> None:
    pos = [Position("AAPL", OrderSide.BUY, 10, 100.0, last_price=100.0),
           Position("TSLA", OrderSide.SELL, 5, 400.0, last_price=400.0)]
    out = perf.exposure_by_symbol(pos, 10_000.0)
    assert out[0] == {"symbol": "TSLA", "market_value": -2000.0, "pct_of_equity": -0.2}
    assert out[1]["pct_of_equity"] == pytest.approx(0.1)


def test_range_start() -> None:
    now = datetime(2026, 12, 20, tzinfo=UTC)
    assert perf.range_start("1w", now) == now - timedelta(weeks=1)
    assert perf.range_start("all", now) is None
    with pytest.raises(ValueError):
        perf.range_start("5y")


# ── activity feed ───────────────────────────────────────────

def test_activity_log_polling() -> None:
    log, bus = ActivityLog(maxlen=3), EventBus()
    log.attach(bus)
    bus.publish(OrderEvent(order=Order("AAPL", OrderSide.BUY, 1)))
    first = log.record("pause", "x")
    log.record("resume", "y")
    log.record("kill", "z", level="critical")
    items = log.recent()
    assert [i.kind for i in items] == ["kill", "resume", "pause"]   # maxlen drops oldest
    assert [i.kind for i in log.recent(after_id=first.id)] == ["kill", "resume"]


def test_engine_records_activity() -> None:
    eng, _ = _engine(TradingLimits(max_order_value=10.0))
    eng.on_bar("AAPL", pd.DataFrame({"close": [100.0], "volume": [1e6]}))
    eng.pause("test")
    kinds = [a.kind for a in eng.activity.recent()]
    assert kinds[0] == "pause" and "blocked" in kinds and "signal" in kinds


# ── endpoints ───────────────────────────────────────────────

@pytest.fixture
def store(tmp_path):
    st = TradingStore(f"sqlite:///{tmp_path / 't.db'}")
    yield st
    st.dispose()


def _client(eng, history=None) -> TestClient:  # noqa: ANN001
    app = create_app(eng, ApiSettings(token=READ), history=history)
    return TestClient(app, client=("127.0.0.1", 5000))


H = {"Authorization": f"Bearer {READ}"}


def test_health_endpoints_need_no_token_but_stay_private() -> None:
    eng, broker = _engine()
    c = _client(eng)
    assert c.get("/healthz").json() == {"status": "ok"}
    assert c.get("/readyz").status_code == 200
    broker.disconnect()
    assert c.get("/readyz").status_code == 503
    outside = TestClient(create_app(eng, ApiSettings(token=READ)), client=("8.8.8.8", 5000))
    assert outside.get("/healthz").status_code == 403


def test_analytics_404_without_database() -> None:
    eng, _ = _engine()
    c = _client(eng)
    for path in ("/api/v1/equity", "/api/v1/pnl/daily", "/api/v1/performance"):
        assert c.get(path, headers=H).status_code == 404
    assert c.get("/api/v1/activity", headers=H).status_code == 200


def test_analytics_endpoints_with_database(store) -> None:
    eng, broker = _engine()
    bus = EventBus()
    rec = TradeRecorder(store, broker_name="paper", mode="paper", book="paper:t")
    rec.start(["AAPL"], 100_000.0, bus)
    bus.publish(OrderEvent(order=broker.submit_order(Order("AAPL", OrderSide.BUY, 10))))
    rec.sync(broker)
    broker.set_price("AAPL", 110.0)
    bus.publish(OrderEvent(order=broker.close_position("AAPL")))  # type: ignore[arg-type]
    rec.sync(broker)

    c = _client(eng, HistorySource(store, book="paper:t"))
    eq = c.get("/api/v1/equity?range=all", headers=H).json()
    assert len(eq["points"]) == 2 and eq["points"][0]["t"].endswith("Z")
    assert c.get("/api/v1/equity?range=bad", headers=H).status_code == 400

    (today,) = c.get("/api/v1/pnl/daily?days=7", headers=H).json()
    assert today["trades"] == 1 and today["realised_pnl"] == pytest.approx(100.0, rel=0.05)

    p = c.get("/api/v1/performance", headers=H).json()
    assert p["trades"] == 1 and p["win_rate"] == 1.0 and p["exposure"] == []

    acts = c.get("/api/v1/activity?limit=5", headers=H).json()
    assert isinstance(acts, list)
    assert c.get("/api/v1/activity").status_code == 401
