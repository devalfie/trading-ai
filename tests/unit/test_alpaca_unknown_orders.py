"""A submit whose outcome can't be learned must never lead to a second order."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from tests.unit.test_alpaca import APIError, FakeTradingClient, _broker, _position
from tests.unit.test_limits import _engine
from trading_ai.core.exceptions import OrderOutcomeUnknownError, OrderRejectedError
from trading_ai.core.models import Order, OrderSide, OrderStatus


class Outage(FakeTradingClient):
    """The order reaches Alpaca, then both the reply and the lookup are lost."""

    def __init__(self) -> None:
        super().__init__(fail_after_accept=True)
        self.down = True

    def get_order_by_client_id(self, client_id: str) -> Any:
        if self.down:
            raise ConnectionError("network unreachable")
        return super().get_order_by_client_id(client_id)


def test_unknown_outcome_blocks_a_second_buy() -> None:
    api = Outage()
    broker = _broker(api)
    with pytest.raises(OrderOutcomeUnknownError):
        broker.submit_order(Order("AAPL", OrderSide.BUY, 1, client_id="tai-1"))
    api.fail = False                         # the next submit would work
    with pytest.raises(OrderOutcomeUnknownError):
        broker.submit_order(Order("AAPL", OrderSide.BUY, 1, client_id="tai-2"))
    assert len(api.sent) == 1
    broker.submit_order(Order("MSFT", OrderSide.BUY, 1, client_id="tai-3"))   # others go on


def _fill(api: FakeTradingClient, client_id: str) -> None:
    api.by_client[client_id].status = "filled"
    api.by_client[client_id].filled_qty = "1"
    api.by_client[client_id].filled_avg_price = "100"


def test_settles_as_filled_once_the_lookup_works_again() -> None:
    api = Outage()
    broker = _broker(api)
    with pytest.raises(OrderOutcomeUnknownError):
        broker.submit_order(Order("AAPL", OrderSide.BUY, 1, client_id="tai-1"))
    assert broker.settle_unknown() == []
    api.down = False
    assert broker.settle_unknown() == []          # found, but not filled yet
    _fill(api, "tai-1")
    ((order, filled),) = broker.settle_unknown()
    assert filled and order.status == OrderStatus.FILLED and order.filled_qty == 1


def test_not_found_counts_only_after_the_grace_period() -> None:
    class Lost(Outage):
        def get_order_by_client_id(self, client_id: str) -> Any:
            raise APIError("{}", SimpleNamespace(response=SimpleNamespace(status_code=404)))

    api = Lost()
    broker = _broker(api)
    now = [0.0]
    broker._monotonic = lambda: now[0]
    with pytest.raises(OrderOutcomeUnknownError):
        broker.submit_order(Order("AAPL", OrderSide.BUY, 1, client_id="tai-1"))
    now[0] = 119
    assert broker.settle_unknown() == []
    now[0] = 121
    ((order, filled),) = broker.settle_unknown()
    assert not filled and order.status == OrderStatus.REJECTED
    api.fail = False
    broker.submit_order(Order("AAPL", OrderSide.BUY, 1, client_id="tai-2"))


def test_held_shares_can_still_be_sold_while_a_buy_is_unknown() -> None:
    api = Outage()
    broker = _broker(api)
    with pytest.raises(OrderOutcomeUnknownError):
        broker.submit_order(Order("AAPL", OrderSide.BUY, 1, client_id="tai-1"))
    api.positions["AAPL"] = _position("AAPL", "2", "long")
    with pytest.raises(OrderOutcomeUnknownError):          # that sell is now unknown too
        broker.submit_order(Order("AAPL", OrderSide.SELL, 2, client_id="tai-2"))
    with pytest.raises(OrderOutcomeUnknownError):          # so it is never sent twice
        broker.submit_order(Order("AAPL", OrderSide.SELL, 2, client_id="tai-3"))
    assert [r.client_order_id for r in api.sent] == ["tai-1", "tai-2"]


def test_an_error_before_sending_is_a_plain_rejection() -> None:
    class NoAsset(FakeTradingClient):
        def get_asset(self, symbol: str) -> Any:
            raise ConnectionError("down")

    api = NoAsset()
    with pytest.raises(OrderRejectedError):
        _broker(api).submit_order(Order("AAPL", OrderSide.SELL, 1))
    assert api.sent == []


def test_engine_sets_the_stop_when_an_unknown_entry_turns_out_filled(
        monkeypatch: pytest.MonkeyPatch) -> None:
    engine, paper = _engine()
    real = paper.submit_order
    sent: list[Order] = []

    def lose_reply(order: Order) -> Order:
        sent.append(order)
        real(order)
        order.status = OrderStatus.PENDING
        raise OrderOutcomeUnknownError(order.order_id, "timeout")

    from tests.unit.test_runtime_service import bars, ny
    monkeypatch.setattr(paper, "submit_order", lose_reply)
    paper.set_price("AAPL", 100.0)
    engine.on_bar("AAPL", bars(ny(2026, 12, 21, 11)))
    assert len(sent) == 1 and engine.exits.levels("AAPL") is None
    paper.settle_unknown = lambda: [(sent[0], True)]
    engine.check_exits()
    assert engine.exits.levels("AAPL") is not None


def test_a_fill_found_while_blocking_is_still_handed_to_the_engine() -> None:
    api = Outage()
    broker = _broker(api)
    with pytest.raises(OrderOutcomeUnknownError):
        broker.submit_order(Order("AAPL", OrderSide.BUY, 1, client_id="tai-1"))
    api.down, api.fail = False, False
    _fill(api, "tai-1")
    broker.submit_order(Order("AAPL", OrderSide.BUY, 1, client_id="tai-2"))   # settles first
    ((order, filled),) = broker.settle_unknown()
    assert filled and order.client_id == "tai-1"
    assert broker.settle_unknown() == []
