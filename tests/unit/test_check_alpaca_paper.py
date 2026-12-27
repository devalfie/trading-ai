"""The paper-account check, run against a stand-in (never a real account)."""

from __future__ import annotations

import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from alpaca.common.exceptions import APIError

from tests.unit.test_alpaca import FakeTradingClient, _broker, _position, _raw_order, aenums

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import check_alpaca_paper as script  # noqa: E402

OPEN, DONE, GONE = (aenums.OrderStatus.NEW, aenums.OrderStatus.FILLED,
                    aenums.OrderStatus.CANCELED)


class Paper(FakeTradingClient):
    """Market orders fill at once; stops rest and hold their shares."""

    def __init__(self) -> None:
        super().__init__()
        self.book: dict[str, SimpleNamespace] = {}
        self.qty = 0.0
        self.is_open = True
        self.keeps = 90             # days a lasting order rests
        self.no_gtc = False         # True: refuses a lasting stop
        self.loose = False          # True: sells what isn't held, as a margin account does

    def get_clock(self) -> SimpleNamespace:
        return SimpleNamespace(is_open=self.is_open)

    def submit_order(self, order_data: Any) -> SimpleNamespace:
        stop = getattr(order_data, "stop_price", None)
        q = float(order_data.qty)
        sell = order_data.side == aenums.OrderSide.SELL
        if sell and not self.loose and q > self.qty - sum(float(o.qty) for o in self._open()) + 1e-9:
            raise RuntimeError("insufficient qty available")
        if self.no_gtc and order_data.time_in_force == aenums.TimeInForce.GTC:
            raise APIError('{"code": 42210000, "message": "no"}', SimpleNamespace(
                response=SimpleNamespace(status_code=422), request=None))
        self.sent.append(order_data)
        raw = _raw_order(id=uuid.uuid4(), symbol=order_data.symbol, side=order_data.side,
                         qty=str(order_data.qty), stop_price=str(stop) if stop else None,
                         client_order_id=order_data.client_order_id,
                         time_in_force=order_data.time_in_force,
                         order_type=aenums.OrderType.STOP if stop else aenums.OrderType.MARKET,
                         status=OPEN if stop else DONE,
                         submitted_at=datetime.now(UTC),
                         expires_at=datetime.now(UTC) + timedelta(days=self.keeps),
                         filled_qty="0" if stop else str(order_data.qty),
                         filled_avg_price=None if stop else "12.01")
        self.book[str(raw.id)] = raw
        if not stop:
            self.qty = round(self.qty + (-q if sell else q), 9)
            self.positions.clear()
            if self.qty:
                self.positions[order_data.symbol] = _position(
                    order_data.symbol, str(self.qty), "long" if self.qty > 0 else "short")
        return raw

    def _open(self) -> list[SimpleNamespace]:
        return [o for o in self.book.values() if o.status == OPEN]

    def get_orders(self, filter: Any = None) -> list[SimpleNamespace]:  # noqa: A002
        return self._open()

    def get_order_by_id(self, order_id: str) -> SimpleNamespace:
        return self.book[order_id]

    def cancel_order_by_id(self, order_id: str) -> None:
        self.book[order_id].status = GONE


def paper(**kw: Any) -> tuple[Paper, Any]:
    api = Paper()
    data = SimpleNamespace(get_stock_latest_trade=lambda r: {"F": SimpleNamespace(price=12.0)},
                           get_stock_latest_quote=lambda r: {})
    broker = _broker(api, data=data, lasting_stops=True, **kw)
    broker._sleep = lambda s: None
    return api, broker


def run(broker: Any) -> bool:
    return script.check(broker, "F", sleep=lambda s: None)


def test_passes_and_leaves_nothing_behind(capsys: pytest.CaptureFixture[str]) -> None:
    api, broker = paper()
    assert run(broker), capsys.readouterr().out
    assert api.qty == 0 and api._open() == []


def test_a_broken_oversell_guard_fails_and_is_still_cleaned_up(
        capsys: pytest.CaptureFixture[str]) -> None:
    api, broker = paper(allow_short=True)          # stands for a guard that does nothing
    api.loose = True
    assert not run(broker)
    assert "FAIL  a sale of more than is held is refused" in capsys.readouterr().out
    assert api.qty == 0 and api._open() == []


@pytest.mark.parametrize("fault, line", [
    ("no_gtc", "FAIL  a lasting stop on the whole share and a day stop on the part"),
    ("keeps", "FAIL  Alpaca keeps the lasting stop for longer"),
])
def test_an_account_that_treats_lasting_stops_differently_fails(
        fault: str, line: str, capsys: pytest.CaptureFixture[str]) -> None:
    api, broker = paper()
    setattr(api, fault, 30 if fault == "keeps" else True)
    assert not run(broker)
    assert line in capsys.readouterr().out
    assert api.qty == 0 and api._open() == []


@pytest.mark.parametrize("why", ["live", "closed", "holding"])
def test_refuses_without_sending_anything(why: str) -> None:
    api, broker = paper()
    if why == "live":
        broker._base_url = "https://api.alpaca.markets"
    elif why == "closed":
        api.is_open = False
    else:
        api.positions["AAPL"] = _position("AAPL", "1", "long")
    assert not run(broker)
    assert api.sent == []


def test_without_run_it_only_explains(capsys: pytest.CaptureFixture[str]) -> None:
    assert script.main([]) == 0
    assert "--run" in capsys.readouterr().out
