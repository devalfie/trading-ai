"""Smart execution (stream X): marketable limits, timeout fallback, TWAP, TCA."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from trading_ai.brokers.paper import CommissionModel, PaperBroker, SlippageModel
from trading_ai.core.exceptions import OrderRejectedError
from trading_ai.core.ids import new_client_id
from trading_ai.core.models import Order, OrderSide, OrderStatus, OrderType
from trading_ai.execution import (
    ExecutionConfig,
    LastPriceQuotes,
    Quote,
    SmartExecutionBroker,
    TcaStore,
    slippage_bps,
    split_quantity,
)
from trading_ai.execution.api import tca_router
from trading_ai.execution.broker import is_child_client_id, marketable_limit, round_to_tick

T0 = datetime(2026, 12, 21, 15, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> datetime:
        self.now += timedelta(seconds=seconds)
        return self.now


class VenueBroker(PaperBroker):
    """Paper broker whose limit orders can be made to rest, like a real venue."""

    def __init__(self, **kw: object) -> None:
        super().__init__(initial_capital=1_000_000.0, commission=CommissionModel(pct_fee=0.0),
                         slippage=SlippageModel(max_bps=0.0), **kw)  # type: ignore[arg-type]
        self.fill_limits = True
        self.submitted: list[Order] = []

    def _can_fill_limit(self, order: Order, current_price: float) -> bool:
        return self.fill_limits and super()._can_fill_limit(order, current_price)

    def submit_order(self, order: Order) -> Order:
        self.submitted.append(order)
        return super().submit_order(order)

    def fill_resting(self, order: Order, qty: float, price: float) -> None:
        self._execute_fill(order, fill_price=price, fill_qty=qty)

    def get_recent_orders(self, since: datetime) -> list[Order]:
        return list(self._orders.values())


@pytest.fixture
def venue() -> VenueBroker:
    b = VenueBroker()
    b.connect()
    b.set_price("AAPL", 100.0)
    return b


@pytest.fixture
def tca(tmp_path) -> TcaStore:  # type: ignore[no-untyped-def]
    return TcaStore(f"sqlite:///{tmp_path / 'tca.db'}", book="paper:test")


def smart(venue: VenueBroker, tca: TcaStore | None = None, clock: Clock | None = None,
          **cfg: object) -> SmartExecutionBroker:
    config = ExecutionConfig(mode="smart", **cfg)  # type: ignore[arg-type]
    return SmartExecutionBroker(venue, config, tca=tca, clock=clock or Clock(),
                                quotes=LastPriceQuotes(venue, half_spread_bps=5.0))


def buy(qty: float, symbol: str = "AAPL") -> Order:
    return Order(symbol=symbol, side=OrderSide.BUY, quantity=qty, client_id=new_client_id())


# ── Pure helpers ─────────────────────────────────────────────

def test_config_defaults_off_and_reads_env() -> None:
    assert ExecutionConfig.from_env({}).mode == "off"
    cfg = ExecutionConfig.from_env({"TRADING_EXEC_MODE": "SMART", "TRADING_EXEC_TWAP_SLICES": "3",
                                    "TRADING_EXEC_LIMIT_TIMEOUT_S": "5", "TRADING_EXEC_FALLBACK": "cancel"})
    assert (cfg.enabled, cfg.twap_slices, cfg.limit_timeout_s, cfg.fallback) == (True, 3, 5.0, "cancel")
    with pytest.raises(ValueError):
        ExecutionConfig.from_env({"TRADING_EXEC_MODE": "fast"})
    with pytest.raises(ValueError):
        ExecutionConfig(twap_slices=0)


def test_split_quantity() -> None:
    assert split_quantity(10, 3) == [4.0, 3.0, 3.0]
    assert split_quantity(2, 5) == [1.0, 1.0]
    parts = split_quantity(1.5, 4)
    assert len(parts) == 4 and sum(parts) == pytest.approx(1.5)
    assert split_quantity(7, 1) == [7.0]


def test_limit_price_rounding_and_cap() -> None:
    assert round_to_tick(100.001, OrderSide.BUY) == 100.01
    assert round_to_tick(100.009, OrderSide.SELL) == 100.0
    assert round_to_tick(0.123456, OrderSide.BUY) == 0.1235
    cfg = ExecutionConfig(mode="smart", limit_offset_bps=2, max_slippage_bps=50)
    q = Quote("X", 99.95, 100.05, T0)
    assert marketable_limit(OrderSide.BUY, q, cfg) == 100.08      # ask + 2 bps, rounded up
    assert marketable_limit(OrderSide.SELL, q, cfg) == 99.93      # bid - 2 bps, rounded down
    wide = Quote("X", 90.0, 110.0, T0)                            # 2000 bps spread
    assert marketable_limit(OrderSide.BUY, wide, cfg) == 100.5    # capped at mid + 50 bps


def test_slippage_sign() -> None:
    assert slippage_bps(OrderSide.BUY, 100.1, 100.0) == pytest.approx(10.0)
    assert slippage_bps(OrderSide.SELL, 100.1, 100.0) == pytest.approx(-10.0)
    assert is_child_client_id("tai-abc-s2m") and not is_child_client_id("tai-abc")


# ── Pass-through ────────────────────────────────────────────

def test_mode_off_and_non_market_orders_pass_through(venue: VenueBroker) -> None:
    off = SmartExecutionBroker(venue, ExecutionConfig(mode="off"))
    o = off.submit_order(buy(10))
    assert venue.submitted[-1] is o and o.order_type == OrderType.MARKET
    on = smart(venue)
    lim = Order(symbol="AAPL", side=OrderSide.BUY, quantity=1, order_type=OrderType.LIMIT,
                limit_price=99.0)
    assert on.submit_order(lim) is lim and venue.submitted[-1] is lim
    assert on.get_latest_price("AAPL") == 100.0
    on.set_price("AAPL", 101.0)          # broker-specific extras reach the inner broker
    assert venue.get_latest_price("AAPL") == 101.0


# ── Marketable limit ────────────────────────────────────────

def test_small_order_fills_as_one_marketable_limit(venue: VenueBroker, tca: TcaStore) -> None:
    sb = smart(venue, tca)
    parent = buy(10)
    out = sb.submit_order(parent)
    assert out is parent and parent.status == OrderStatus.FILLED
    child = venue.submitted[-1]
    assert child.order_type == OrderType.LIMIT and child.client_id == f"{parent.client_id}-s1"
    assert child.limit_price == 100.08                       # ask 100.05 + 2 bps
    assert parent.filled_qty == 10 and parent.filled_price == pytest.approx(100.08)
    assert sb.get_order_status(parent.order_id) is parent
    assert sb.get_open_orders() == []
    rows = tca.recent()
    assert len(rows) == 1
    r = rows[0]
    assert (r["kind"], r["slice_no"], r["quantity"], r["book"]) == ("limit", 1, 10, "paper:test")
    assert r["arrival_mid"] == pytest.approx(100.0) and r["spread_bps"] == pytest.approx(10.0)
    assert r["slippage_bps"] == pytest.approx(8.0)
    assert r["cost_usd"] == pytest.approx(0.8)


def test_resting_limit_times_out_then_market_fallback(venue: VenueBroker, tca: TcaStore) -> None:
    clock = Clock()
    sb = smart(venue, tca, clock, limit_timeout_s=20)
    venue.fill_limits = False
    parent = sb.submit_order(buy(10))
    limit_child = venue.submitted[-1]
    assert parent.status == OrderStatus.SUBMITTED
    assert sb.get_open_orders() == [parent]                  # child hidden, parent shown
    assert sb.get_recent_orders(T0) == []                    # recorder never sees children
    venue.fill_resting(limit_child, 4, 100.02)               # partial fill while resting
    sb.tick(clock.advance(5))
    assert parent.status == OrderStatus.PARTIAL and parent.filled_qty == 4
    sb.tick(clock.advance(16))                               # past the timeout
    assert limit_child.status == OrderStatus.CANCELLED
    market_child = venue.submitted[-1]
    assert market_child.order_type == OrderType.MARKET
    assert market_child.quantity == 6 and market_child.client_id == f"{parent.client_id}-s1m"
    assert parent.status == OrderStatus.FILLED and parent.filled_qty == 10
    assert parent.filled_price == pytest.approx((4 * 100.02 + 6 * 100.0) / 10)
    kinds = sorted((r["kind"], r["quantity"]) for r in tca.recent())
    assert kinds == [("limit", 4), ("market", 6)]


def test_fallback_cancel_leaves_rest_unfilled(venue: VenueBroker) -> None:
    clock = Clock()
    sb = smart(venue, clock=clock, fallback="cancel", limit_timeout_s=10)
    venue.fill_limits = False
    parent = sb.submit_order(buy(10))
    sb.tick(clock.advance(11))
    assert parent.status == OrderStatus.CANCELLED and parent.filled_qty == 0
    assert all(o.order_type == OrderType.LIMIT for o in venue.submitted)


def test_first_child_rejection_reaches_the_engine(venue: VenueBroker) -> None:
    sb = smart(venue)
    with pytest.raises(OrderRejectedError):
        sb.submit_order(buy(1_000_000))                      # far beyond buying power
    assert sb.working == []


# ── TWAP ────────────────────────────────────────────────────

def test_large_order_is_sliced_across_ticks(venue: VenueBroker, tca: TcaStore) -> None:
    clock = Clock()
    sb = smart(venue, tca, clock, twap_min_notional=10_000, twap_slices=4, twap_interval_s=60)
    parent = sb.submit_order(buy(200))                       # $20k notional → 4 x 50
    assert parent.status == OrderStatus.PARTIAL and parent.filled_qty == 50
    sb.tick(clock.advance(30))
    assert parent.filled_qty == 50                           # next slice not due yet
    venue.set_price("AAPL", 101.0)
    for _ in range(3):
        sb.tick(clock.advance(60))
    assert parent.status == OrderStatus.FILLED and parent.filled_qty == 200
    ids = [o.client_id for o in venue.submitted]
    assert ids == [f"{parent.client_id}-s{i}" for i in range(1, 5)]
    rows = tca.recent()
    assert len(rows) == 4 and {r["parent_client_id"] for r in rows} == {parent.client_id}
    late = [r for r in rows if r["slice_no"] > 1]
    # Market moved up 1 %: shortfall vs arrival includes it, slice slippage doesn't.
    assert all(r["slippage_bps"] > 100 for r in late)
    assert all(r["slice_slippage_bps"] < 10 for r in late)
    assert sb.get_recent_orders(T0) == []


def test_exit_stops_a_working_twap_and_closes_at_market(venue: VenueBroker) -> None:
    clock = Clock()
    sb = smart(venue, clock=clock, twap_min_notional=10_000, twap_slices=4)
    parent = sb.submit_order(buy(200))
    close = sb.close_position("AAPL", notes="stop hit")
    assert close is not None and close.order_type == OrderType.MARKET and close.quantity == 50
    assert parent.status == OrderStatus.CANCELLED and parent.filled_qty == 50
    n = len(venue.submitted)
    sb.tick(clock.advance(600))
    assert len(venue.submitted) == n and venue.get_position("AAPL") is None


def test_kill_switch_cancels_resting_children(venue: VenueBroker) -> None:
    sb = smart(venue)
    venue.fill_limits = False
    parent = sb.submit_order(buy(10))
    child = venue.submitted[-1]
    sb.close_all_positions()
    assert child.status == OrderStatus.CANCELLED and parent.status == OrderStatus.CANCELLED


def test_halted_engine_stops_working_orders(venue: VenueBroker) -> None:
    clock = Clock()
    halted = {"v": False}
    sb = smart(venue, clock=clock, twap_min_notional=10_000, twap_slices=4)
    sb.halted = lambda: halted["v"]
    parent = sb.submit_order(buy(200))
    halted["v"] = True
    sb.tick(clock.advance(120))
    assert parent.status == OrderStatus.CANCELLED and parent.filled_qty == 50
    halted["v"] = False
    sb.tick(clock.advance(120))
    assert parent.filled_qty == 50


def test_worker_thread_finishes_a_twap() -> None:
    venue = VenueBroker()
    venue.connect()
    venue.set_price("AAPL", 100.0)
    sb = SmartExecutionBroker(venue, ExecutionConfig(mode="smart", twap_min_notional=1_000,
                                                     twap_slices=3, twap_interval_s=0,
                                                     tick_interval_s=0.01))
    parent = sb.submit_order(buy(30))
    sb.start()
    try:
        for _ in range(200):
            if parent.status == OrderStatus.FILLED:
                break
            import time
            time.sleep(0.01)
    finally:
        sb.stop()
    assert parent.status == OrderStatus.FILLED and parent.filled_qty == 30


# ── Recorder integration ────────────────────────────────────

def test_recorder_records_the_parent_once(venue: VenueBroker, tmp_path) -> None:  # type: ignore[no-untyped-def]
    from trading_ai.storage import TradeRecorder, TradingStore
    store = TradingStore(f"sqlite:///{tmp_path / 'trading.db'}")
    rec = TradeRecorder(store, broker_name="paper", mode="paper", book="paper:x")
    clock = Clock()
    sb = smart(venue, clock=clock, twap_min_notional=10_000, twap_slices=4, twap_interval_s=1)
    parent = sb.submit_order(buy(200))
    rec.record_order(parent)
    for _ in range(4):
        sb.tick(clock.advance(2))
    rec.sync(sb)
    fills = store.fills_for_book("paper:x")
    assert sum(f["quantity"] for f in fills) == pytest.approx(200)
    assert {f["order_id"] for f in fills} == {parent.order_id}
    assert rec.expected_positions() == {"AAPL": pytest.approx(200)}


# ── Store and API ───────────────────────────────────────────

def test_summary_and_api(venue: VenueBroker, tca: TcaStore) -> None:
    clock = Clock()
    sb = smart(venue, tca, clock, limit_timeout_s=1)
    sb.submit_order(buy(10))
    venue.fill_limits = False
    sb.submit_order(buy(10))
    sb.tick(clock.advance(2))                                # → market fallback
    s = tca.summary(days=None)
    assert s["fills"] == 2 and s["orders"] == 2
    assert s["limit_fill_share"] == pytest.approx(0.5, abs=0.01)
    assert set(s["by_symbol"]) == {"AAPL"}

    app = FastAPI()
    app.include_router(tca_router(tca))
    client = TestClient(app)
    fills = client.get("/api/v1/execution/fills", params={"limit": 5}).json()
    assert len(fills) == 2 and fills[0]["kind"] == "market"
    assert client.get("/api/v1/execution/fills", params={"symbol": "MSFT"}).json() == []
    summary = client.get("/api/v1/execution/summary").json()
    assert summary["fills"] == 2 and summary["days"] == 30
    assert client.get("/api/v1/execution/fills", params={"limit": 0}).status_code == 422


# ── Alpaca quotes ───────────────────────────────────────────

def test_alpaca_quotes_use_bid_ask_and_fall_back() -> None:
    pytest.importorskip("alpaca")
    from types import SimpleNamespace

    from trading_ai.execution import AlpacaQuotes

    class Data:
        def __init__(self, bid: float, ask: float) -> None:
            self.bid, self.ask = bid, ask
            self.requests: list[object] = []

        def get_stock_latest_quote(self, req: object) -> dict[str, SimpleNamespace]:
            self.requests.append(req)
            return {"AAPL": SimpleNamespace(bid_price=self.bid, ask_price=self.ask, timestamp=T0)}

    broker = SimpleNamespace(_data=Data(99.9, 100.1), _data_feed="iex",
                             get_latest_price=lambda s: 50.0)
    q = AlpacaQuotes(broker).get("AAPL")
    assert (q.bid, q.ask, q.source) == (99.9, 100.1, "broker")
    assert broker._data.requests[0].feed.value == "iex"
    assert AlpacaQuotes(broker).get("BTC/USD").source == "last"          # crypto: last price
    broker._data = Data(0.0, 100.1)                                      # no bid: fall back
    q = AlpacaQuotes(broker, half_spread_bps=10).get("AAPL")
    assert q.source == "last" and q.mid == pytest.approx(50.0)
