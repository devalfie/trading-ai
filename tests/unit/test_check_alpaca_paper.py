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
        self.words = "position does not exist"

    def get_clock(self) -> SimpleNamespace:
        return SimpleNamespace(is_open=self.is_open)

    def get_open_position(self, symbol: str) -> SimpleNamespace:
        if symbol not in self.positions:
            raise RuntimeError(self.words)
        return self.positions[symbol]

    def submit_order(self, order_data: Any) -> SimpleNamespace:
        stop = getattr(order_data, "stop_price", None)
        limit = getattr(order_data, "limit_price", None)
        rests = bool(stop or limit)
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
                         limit_price=str(limit) if limit else None,
                         order_type=(aenums.OrderType.STOP if stop else aenums.OrderType.LIMIT
                                     if limit else aenums.OrderType.MARKET),
                         status=OPEN if rests else DONE,
                         submitted_at=datetime.now(UTC),
                         expires_at=datetime.now(UTC) + timedelta(days=self.keeps),
                         filled_qty="0" if rests else str(order_data.qty),
                         filled_avg_price=None if rests else "12.01")
        self.book[str(raw.id)] = raw
        if not rests:
            self.qty = round(self.qty + (-q if sell else q), 9)
            self.positions.clear()
            if self.qty:
                self.positions[order_data.symbol] = _position(
                    order_data.symbol, str(self.qty), "long" if self.qty > 0 else "short")
        return raw

    def _open(self) -> list[SimpleNamespace]:
        return [o for o in self.book.values() if o.status == OPEN]

    def get_orders(self, filter: Any = None) -> list[SimpleNamespace]:  # noqa: A002
        both = getattr(getattr(filter, "status", None), "value", "open") == "all"
        return list(self.book.values()) if both else self._open()

    def get_order_by_id(self, order_id: str) -> SimpleNamespace:
        return self.book[order_id]

    def cancel_order_by_id(self, order_id: str) -> None:
        self.book[order_id].status = GONE


def paper(**kw: Any) -> tuple[Paper, Any]:
    api = Paper()
    data = SimpleNamespace(get_stock_latest_trade=lambda r: {"F": SimpleNamespace(price=12.0)},
                           get_stock_latest_quote=lambda r: {})
    broker = _broker(api, data=data, **kw)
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
    ("no_gtc", "FAIL  Alpaca takes a lasting stop on the whole share next to a day stop"),
    ("keeps", "FAIL  Alpaca keeps a lasting stop for more than 60 days"),
    ("words", "FAIL  Alpaca's answer for 'nothing held'"),
])
def test_an_alpaca_that_behaves_differently_fails(
        fault: str, line: str, capsys: pytest.CaptureFixture[str]) -> None:
    api, broker = paper()
    setattr(api, fault, {"keeps": 30, "words": "nothing here"}.get(fault, True))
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


def test_an_emergency_stop_that_sells_nothing_fails_and_is_cleaned_up(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """What the engine did before PR 237: an unanswered lookup read as "nothing held"."""
    api, broker = paper()
    monkeypatch.setattr(type(broker), "close_position", lambda self, symbol, notes="": None)
    assert not run(broker)
    assert "FAIL  the emergency stop sells everything" in capsys.readouterr().out
    assert api.qty == 0 and api._open() == []


def test_a_slow_order_list_is_not_called_a_failure(capsys: pytest.CaptureFixture[str]) -> None:
    api, broker = paper()
    seen: set[str] = set()
    now = api._open

    def lagging(filter: Any = None) -> list[SimpleNamespace]:  # noqa: A002
        orders = now()
        known = [o for o in orders if str(o.id) in seen]
        seen.update(str(o.id) for o in orders)
        return list(api.book.values()) if filter.status.value == "all" else known

    api.get_orders = lagging  # type: ignore[method-assign]
    run(broker)
    out = capsys.readouterr().out
    assert "PASS  a stop-loss rests at Alpaca" in out
    assert "PASS  Alpaca takes a lasting stop" in out
    assert api.qty == 0 and now() == []


def test_the_clean_up_outlasts_a_sale_with_a_lost_answer(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """The broker takes no new order for the stock until the lost one is settled."""
    api, broker = paper()
    api.qty = 1.2
    api.positions["F"] = _position("F", "1.2", "long")
    clock = [0.0]
    broker._monotonic = lambda: clock[0]
    monkeypatch.setattr(script.time, "monotonic", lambda: clock[0])
    send, lost = api.submit_order, []

    def lose_the_first(order_data: Any) -> SimpleNamespace:
        if not lost:
            lost.append(order_data)
            raise TimeoutError("no answer")
        return send(order_data)

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    api.submit_order = lose_the_first  # type: ignore[method-assign]
    api.get_order_by_client_id = lambda _id: (_ for _ in ()).throw(  # type: ignore[method-assign]
        APIError('{"code": 40410000, "message": "order not found"}', SimpleNamespace(
            response=SimpleNamespace(status_code=404), request=None)))
    assert script._clean_up(broker, "F", sleep), capsys.readouterr().out
    assert api.qty == 0 and 120 <= clock[0] <= 180


def test_without_keys_it_says_what_to_do(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                         capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(script.logger, "remove", lambda *a: None)
    monkeypatch.setattr(script.logger, "add", lambda *a, **k: 0)
    for name in ("ALPACA_API_KEY", "ALPACA_SECRET_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert script.main(["--run"]) == 1
    assert "setup.ps1" in capsys.readouterr().out
