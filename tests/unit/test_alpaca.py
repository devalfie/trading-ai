"""AlpacaBroker on the official alpaca-py SDK, against an in-memory fake TradingClient."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest

pytest.importorskip("alpaca", reason="alpaca-py not installed (pip install '.[alpaca]')")

from alpaca.common.exceptions import APIError  # noqa: E402
from alpaca.trading import enums as aenums  # noqa: E402
from alpaca.trading.requests import (  # noqa: E402
    GetOrdersRequest,
    LimitOrderRequest,
    MarketOrderRequest,
)

from trading_ai.brokers import alpaca as alpaca_mod  # noqa: E402
from trading_ai.brokers.alpaca import AlpacaBroker  # noqa: E402
from trading_ai.core.exceptions import OrderRejectedError  # noqa: E402
from trading_ai.core.models import (  # noqa: E402
    Order,
    OrderSide,
    OrderStatus,
    OrderType,
    TimeFrame,
)

T0 = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)


def _raw_order(**kw: Any) -> SimpleNamespace:
    """Shaped like alpaca.trading.models.Order: UUID id, str-enum side/status/type."""
    base: dict[str, Any] = dict(
        id=uuid.uuid4(), symbol="AAPL", side=aenums.OrderSide.BUY, qty="1",
        order_type=aenums.OrderType.MARKET, status=aenums.OrderStatus.ACCEPTED,
        filled_qty="0", filled_avg_price=None, limit_price=None, stop_price=None,
        client_order_id=None, submitted_at=T0, filled_at=None, legs=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


class FakeTradingClient:
    """The subset of alpaca.trading.client.TradingClient that AlpacaBroker calls."""

    def __init__(self, fail_after_accept: bool = False) -> None:
        self.fail = fail_after_accept
        self.by_client: dict[str, SimpleNamespace] = {}
        self.sent: list[Any] = []
        self.cancelled: list[str] = []
        self.orders: list[SimpleNamespace] = []
        self.order_filters: list[GetOrdersRequest] = []
        self.positions: dict[str, SimpleNamespace] = {}
        self.asset = SimpleNamespace(symbol="AAPL", name="Apple", asset_class=aenums.AssetClass.US_EQUITY,
                                     exchange=aenums.AssetExchange.NASDAQ, tradable=True,
                                     marginable=True, shortable=True)

    def submit_order(self, order_data: Any) -> SimpleNamespace:
        self.sent.append(order_data)
        raw = _raw_order(id=uuid.UUID(int=len(self.sent)), symbol=order_data.symbol,
                         side=order_data.side, qty=str(order_data.qty),
                         client_order_id=order_data.client_order_id)
        if order_data.client_order_id:
            self.by_client[order_data.client_order_id] = raw
        if self.fail:
            raise TimeoutError("read timed out")          # the order DID reach Alpaca
        return raw

    def get_order_by_client_id(self, client_id: str) -> SimpleNamespace:
        return self.by_client[client_id]

    def get_orders(self, filter: GetOrdersRequest | None = None) -> list[SimpleNamespace]:  # noqa: A002
        assert filter is not None
        self.order_filters.append(filter)
        return list(self.orders)

    def cancel_order_by_id(self, order_id: str) -> None:
        self.cancelled.append(order_id)

    def get_open_position(self, symbol: str) -> SimpleNamespace:
        if symbol not in self.positions:
            raise RuntimeError("position does not exist")   # SDK raises APIError 404
        return self.positions[symbol]

    def get_all_positions(self) -> list[SimpleNamespace]:
        return list(self.positions.values())

    def get_asset(self, symbol: str) -> SimpleNamespace:
        return self.asset


def _position(symbol: str, qty: str, side: str) -> SimpleNamespace:
    return SimpleNamespace(symbol=symbol, qty=qty, side=aenums.PositionSide(side),
                           avg_entry_price="100", current_price="101")


def _broker(api: FakeTradingClient, data: Any = None, **kw: Any) -> AlpacaBroker:
    b = AlpacaBroker(api_key="k", secret_key="s", **kw)
    b._api, b._data, b._connected = api, data, True
    return b


# ── idempotent submits ──────────────────────────────────────

def test_sends_client_order_id_as_market_request() -> None:
    api = FakeTradingClient()
    order = _broker(api).submit_order(Order("AAPL", OrderSide.BUY, 1, client_id="tai-abc"))
    (req,) = api.sent
    assert isinstance(req, MarketOrderRequest)
    assert req.client_order_id == "tai-abc" and req.time_in_force == aenums.TimeInForce.DAY
    assert order.order_id == str(api.by_client["tai-abc"].id)
    assert order.status == OrderStatus.SUBMITTED


def test_ambiguous_error_adopts_existing_order() -> None:
    api = FakeTradingClient(fail_after_accept=True)
    order = _broker(api).submit_order(Order("AAPL", OrderSide.BUY, 1, client_id="tai-xyz"))
    assert order.order_id == str(uuid.UUID(int=1)) and order.status == OrderStatus.SUBMITTED
    assert order.submitted_at is not None and len(api.sent) == 1


def test_refusal_is_rejected_not_retried() -> None:
    class Refusing(FakeTradingClient):
        def submit_order(self, order_data: Any) -> SimpleNamespace:
            self.sent.append(order_data)
            raise APIError('{"code": 40310000, "message": "insufficient buying power"}',
                           SimpleNamespace(response=SimpleNamespace(status_code=403)))

    api = Refusing()
    with pytest.raises(OrderRejectedError):
        _broker(api).submit_order(Order("AAPL", OrderSide.BUY, 1))
    assert len(api.sent) == 1


def test_limit_order_request() -> None:
    api = FakeTradingClient()
    _broker(api).submit_order(Order("AAPL", OrderSide.BUY, 3, order_type=OrderType.LIMIT,
                                    limit_price=99.5, time_in_force="gtc"))
    (req,) = api.sent
    assert isinstance(req, LimitOrderRequest) and req.limit_price == 99.5
    assert req.time_in_force == aenums.TimeInForce.GTC


# ── bracket orders ──────────────────────────────────────────

def test_bracket_order_when_enabled() -> None:
    api = FakeTradingClient()
    b = _broker(api, bracket_orders=True)
    o = b.submit_order(Order("AAPL", OrderSide.BUY, 10, client_id="tai-b",
                             stop_loss=95.123, take_profit=110.0))
    (req,) = api.sent
    assert req.order_class == aenums.OrderClass.BRACKET
    assert req.time_in_force == aenums.TimeInForce.GTC
    assert req.stop_loss.stop_price == 95.12 and req.take_profit.limit_price == 110.0
    assert o.broker_exits is True

    o2 = b.submit_order(Order("AAPL", OrderSide.BUY, 2.5, stop_loss=95, take_profit=110))
    assert api.sent[-1].order_class is None and o2.broker_exits is False   # fractional → plain


def test_bracket_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRADING_ALPACA_BRACKET_ORDERS", raising=False)
    api = FakeTradingClient()
    o = _broker(api).submit_order(Order("AAPL", OrderSide.BUY, 10, stop_loss=95, take_profit=110))
    assert o.broker_exits is False and api.sent[0].order_class is None


def test_bracket_env_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRADING_ALPACA_BRACKET_ORDERS", "true")
    assert AlpacaBroker(api_key="k", secret_key="s")._bracket is True


# ── shorts ──────────────────────────────────────────────────

def test_fractional_short_is_rejected() -> None:
    api = FakeTradingClient()
    with pytest.raises(OrderRejectedError):
        _broker(api, allow_short=True).submit_order(Order("AAPL", OrderSide.SELL, 0.5))
    assert api.sent == []


def test_short_quantity_rounded_down_to_whole_shares() -> None:
    api = FakeTradingClient()
    o = _broker(api, allow_short=True).submit_order(Order("AAPL", OrderSide.SELL, 2.7))
    assert o.quantity == 2.0 and api.sent[0].qty == 2.0


def test_short_blocked_when_asset_not_shortable() -> None:
    api = FakeTradingClient()
    api.asset.shortable = False
    with pytest.raises(OrderRejectedError):
        _broker(api).submit_order(Order("AAPL", OrderSide.SELL, 2))


def test_selling_a_long_position_skips_short_checks() -> None:
    api = FakeTradingClient()
    api.positions["AAPL"] = _position("AAPL", "0.5", "long")
    _broker(api).submit_order(Order("AAPL", OrderSide.SELL, 0.5))   # fractional close is fine
    assert api.sent[0].qty == 0.5


# ── orders read back ────────────────────────────────────────

def test_recent_orders_flatten_nested_legs_and_map_fields() -> None:
    api = FakeTradingClient()
    stop_leg = _raw_order(side=aenums.OrderSide.SELL, qty="10", order_type=aenums.OrderType.STOP,
                          stop_price="95", status=aenums.OrderStatus.FILLED, filled_qty="10",
                          filled_avg_price="94.9", filled_at=T0)
    target_leg = _raw_order(side=aenums.OrderSide.SELL, qty="10", order_type=aenums.OrderType.LIMIT,
                            limit_price="110", status=aenums.OrderStatus.CANCELED)
    parent = _raw_order(qty="10", status=aenums.OrderStatus.FILLED, filled_qty="10",
                        filled_avg_price="100", client_order_id="tai-p", legs=[stop_leg, target_leg])
    api.orders = [parent]
    out = _broker(api).get_recent_orders(T0)
    (flt,) = api.order_filters
    assert flt.status == aenums.QueryOrderStatus.ALL and flt.nested is True and flt.after == T0
    assert [o.status for o in out] == [OrderStatus.FILLED, OrderStatus.FILLED, OrderStatus.CANCELLED]
    assert out[0].client_id == "tai-p" and out[0].order_id == str(parent.id)
    assert out[1].order_type == OrderType.STOP and out[1].stop_price == 95.0
    assert out[1].filled_price == pytest.approx(94.9) and out[1].filled_at == T0
    assert out[2].order_type == OrderType.LIMIT and out[2].limit_price == 110.0


@pytest.mark.parametrize(("alpaca_status", "ours"), [
    ("new", OrderStatus.SUBMITTED), ("held", OrderStatus.SUBMITTED),
    ("partially_filled", OrderStatus.PARTIAL), ("filled", OrderStatus.FILLED),
    ("canceled", OrderStatus.CANCELLED), ("rejected", OrderStatus.REJECTED),
    ("expired", OrderStatus.EXPIRED), ("calculated", OrderStatus.PENDING),
])
def test_status_mapping(alpaca_status: str, ours: OrderStatus) -> None:
    b = _broker(FakeTradingClient())
    assert b._convert_order(_raw_order(status=aenums.OrderStatus(alpaca_status))).status == ours


def test_iso_string_timestamps_are_parsed() -> None:
    b = _broker(FakeTradingClient())
    o = b._convert_order(_raw_order(submitted_at="2026-12-20T10:00:00Z", side="buy", status="new"))
    assert o.submitted_at == T0


def test_close_position_cancels_open_legs_first() -> None:
    api = FakeTradingClient()
    leg = _raw_order(id="leg-1", side=aenums.OrderSide.SELL, qty="10", status=aenums.OrderStatus.HELD)
    api.orders = [leg, _raw_order(id="other", symbol="MSFT")]
    api.positions["AAPL"] = _position("AAPL", "10", "long")
    close = _broker(api).close_position("AAPL")
    assert api.cancelled == ["leg-1"]                       # MSFT order untouched
    assert api.order_filters[0].status == aenums.QueryOrderStatus.OPEN
    assert api.order_filters[0].symbols == ["AAPL"]
    assert close is not None and close.side == OrderSide.SELL and api.sent[0].qty == 10.0


# ── account and positions ───────────────────────────────────

def test_positions_long_and_short() -> None:
    api = FakeTradingClient()
    api.positions = {"AAPL": _position("AAPL", "10", "long"),
                     "TSLA": _position("TSLA", "-3", "short")}
    b = _broker(api)
    pos = {p.symbol: p for p in b.get_positions()}
    assert pos["AAPL"].side == OrderSide.BUY and pos["AAPL"].quantity == 10
    assert pos["TSLA"].side == OrderSide.SELL and pos["TSLA"].quantity == 3
    assert b.get_position("NVDA") is None


def test_account_mapping() -> None:
    api = FakeTradingClient()
    api.get_account = lambda: SimpleNamespace(  # type: ignore[attr-defined]
        id=uuid.UUID(int=7), cash="1000.5", equity="2500", buying_power="5000",
        currency="USD", pattern_day_trader=False, daytrade_count=2)
    acct = _broker(api).get_account()
    assert acct.account_id == str(uuid.UUID(int=7)) and acct.cash == 1000.5
    assert acct.equity == 2500 and acct.day_trade_count == 2


def test_account_without_day_trade_fields() -> None:
    """Alpaca removed pattern_day_trader and daytrade_count on 2026-07-06."""
    api = FakeTradingClient()
    api.get_account = lambda: SimpleNamespace(  # type: ignore[attr-defined]
        id=uuid.UUID(int=7), cash="1", equity="2", buying_power="3", currency="USD")
    acct = _broker(api).get_account()
    assert not acct.is_pattern_day_trader and acct.day_trade_count == 0


def test_asset_info() -> None:
    info = _broker(FakeTradingClient()).get_asset_info("AAPL")
    assert info.exchange == "NASDAQ" and info.shortable and info.tradeable


# ── market data ─────────────────────────────────────────────

class FakeDataClient:
    def __init__(self) -> None:
        self.requests: list[Any] = []

    def get_stock_bars(self, request_params: Any) -> SimpleNamespace:
        self.requests.append(request_params)
        idx = pd.MultiIndex.from_tuples(
            [("AAPL", pd.Timestamp("2026-12-18", tz="UTC")),
             ("AAPL", pd.Timestamp("2026-12-19", tz="UTC"))], names=["symbol", "timestamp"])
        df = pd.DataFrame({"open": [1.0, 2.0], "high": [1.5, 2.5], "low": [0.5, 1.5],
                           "close": [1.2, 2.2], "volume": [100.0, 200.0],
                           "trade_count": [5, 6], "vwap": [1.1, 2.1]}, index=idx)
        return SimpleNamespace(df=df)

    def get_stock_latest_trade(self, request_params: Any) -> dict[str, SimpleNamespace]:
        self.requests.append(request_params)
        return {"AAPL": SimpleNamespace(price=123.45)}


def test_bars_drop_symbol_level_and_extra_columns() -> None:
    data = FakeDataClient()
    b = _broker(FakeTradingClient(), data, data_feed="iex")
    bars = b.get_bars("AAPL", TimeFrame.H4, T0)
    assert list(bars.columns) == ["open", "high", "low", "close", "volume"]
    assert len(bars) == 2 and str(bars.index.tz) == "UTC"
    req = data.requests[0]
    assert req.timeframe.amount_value == 4 and req.timeframe.unit_value.value == "Hour"
    assert req.feed.value == "iex"


def test_latest_price() -> None:
    assert _broker(FakeTradingClient(), FakeDataClient()).get_latest_price("AAPL") == 123.45


# ── connect: paper vs live ──────────────────────────────────

@pytest.mark.parametrize(("url", "paper", "override"), [
    ("https://paper-api.alpaca.markets", True, None),
    ("https://paper-api.alpaca.markets/v2/", True, None),
    ("https://api.alpaca.markets", False, None),
    ("http://localhost:9999", False, "http://localhost:9999"),
])
def test_connect_picks_paper_or_live(monkeypatch: pytest.MonkeyPatch, url: str,
                                     paper: bool, override: str | None) -> None:
    made: dict[str, Any] = {}

    class TC(FakeTradingClient):
        def __init__(self, **kw: Any) -> None:
            super().__init__()
            made.update(kw)

        def get_account(self) -> SimpleNamespace:
            return SimpleNamespace()

    monkeypatch.setattr(alpaca_mod, "_import_alpaca", lambda: SimpleNamespace(TradingClient=TC))
    b = AlpacaBroker(api_key="k", secret_key="s", base_url=url)
    b.connect()
    assert b.is_connected()
    assert made["paper"] is paper and made["url_override"] == override


def test_missing_sdk_message(monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins
    real = builtins.__import__

    def fake(name: str, *a: Any, **kw: Any) -> Any:
        if name.startswith("alpaca"):
            raise ImportError(name)
        return real(name, *a, **kw)
    monkeypatch.setattr(builtins, "__import__", fake)
    with pytest.raises(ImportError, match="alpaca-py"):
        alpaca_mod._import_alpaca()


def test_latest_quotes_batches_symbols_and_skips_untimed_trades() -> None:
    data = FakeDataClient()
    data.get_stock_latest_trade = lambda request: {
        "AAPL": SimpleNamespace(price=123.45, timestamp=T0),
        "MSFT": SimpleNamespace(price=1.0, timestamp=None),
    }
    quotes = _broker(FakeTradingClient(), data).get_latest_quotes(["AAPL", "MSFT"])
    assert quotes == {"AAPL": (123.45, T0)}


def test_the_broker_asks_for_the_free_feed_when_none_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALPACA_DATA_FEED", raising=False)
    assert AlpacaBroker(api_key="k", secret_key="s")._data_feed == "iex"
    assert AlpacaBroker(api_key="k", secret_key="s", data_feed="sip")._data_feed == "sip"


# ── small accounts: stocks that can't be bought in parts ──────


def _buy(qty: float) -> Order:
    return Order(symbol="AAPL", side=OrderSide.BUY, quantity=qty, order_type=OrderType.MARKET)


def test_fractional_buy_of_a_whole_share_only_stock_is_rounded_down():
    api = FakeTradingClient()
    api.asset.fractionable = False
    order = _broker(api).submit_order(_buy(2.75))
    assert order.quantity == 2.0
    assert float(api.sent[-1].qty) == 2.0


def test_under_one_share_of_a_whole_share_only_stock_is_refused():
    api = FakeTradingClient()
    api.asset.fractionable = False
    order = _buy(0.4)
    with pytest.raises(OrderRejectedError, match="less than one share"):
        _broker(api).submit_order(order)
    assert api.sent == []
    assert order.status == OrderStatus.REJECTED


def test_fractional_buy_of_a_fractionable_stock_is_sent_as_sized():
    api = FakeTradingClient()
    api.asset.fractionable = True
    assert _broker(api).submit_order(_buy(0.4)).quantity == 0.4


def test_part_share_gets_no_bracket_but_still_a_stop_at_alpaca():
    """A $1,000 account holds parts of a share, which Alpaca can't bracket."""
    api = FakeTradingClient()
    broker = _broker(api, bracket_orders=True, day_stops=True)
    order = _buy(0.4)
    order.stop_loss, order.take_profit = 90.0, 120.0
    assert broker.submit_order(order).broker_exits is False   # the engine watches it
    assert api.sent[-1].order_class is None
    api.positions["AAPL"] = _position("AAPL", "0.4", "long")
    assert broker.sync_protective_stops({"AAPL": 90.0}) == 1
    stop = api.sent[-1]
    assert (float(stop.qty), stop.stop_price) == (0.4, 90.0)
    assert stop.time_in_force == aenums.TimeInForce.DAY
