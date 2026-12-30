"""
Check selling, stop-losses and the emergency stop on the real Alpaca **paper** account.

    python scripts/check_alpaca_paper.py            # says what it would do
    python scripts/check_alpaca_paper.py --run      # during US market hours

On the laptop use deploy\\windows\\check-alpaca.ps1, which also stops the engine
and starts it again. The account must hold nothing and have no open orders. It
buys 1.2 shares of a cheap stock (--symbol, default F) and, whatever happens,
cancels its orders and sells what it bought. Exit code 0: every check passed.

Lasting stops are switched on for part of the check only, so the account can be
tried before TRADING_ALPACA_LASTING_STOPS is set. Splits can't be checked: Alpaca does not apply them to paper accounts.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from loguru import logger

from trading_ai.brokers import alpaca
from trading_ai.core.exceptions import AuthenticationError, OrderRejectedError
from trading_ai.core.models import (
    Order,
    OrderSide,
    OrderStatus,
    OrderType,
    RiskParameters,
    TimeFrame,
)
from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig
from trading_ai.execution.cost_log import CostLog
from trading_ai.execution.quotes import default_quotes
from trading_ai.execution.tca import TcaStore

QUANTITY = 1.2           # one whole share and a part
MAX_PRICE = 50.0         # keeps the whole check under about $60
CLEAN_UP_SECONDS = 180


def _resting(broker: Any, symbol: str) -> list[tuple[float, str]]:
    """(quantity, "day" or "gtc") of every open order, as Alpaca itself says."""
    from alpaca.trading.enums import QueryOrderStatus
    from alpaca.trading.requests import GetOrdersRequest

    raws = broker._api.get_orders(filter=GetOrdersRequest(
        status=QueryOrderStatus.OPEN, symbols=[symbol]))
    return sorted((float(o.qty), str(getattr(o.time_in_force, "value", o.time_in_force)))
                  for o in raws if o.symbol == symbol)


def _lasting_until(broker: Any, symbol: str) -> datetime | None:
    """When Alpaca will drop the lasting stop, as its own order record says."""
    for order in broker.get_open_orders(symbol):
        if order.time_in_force == "gtc":
            until: datetime | None = getattr(broker._api.get_order_by_id(order.order_id),
                                             "expires_at", None)
            return until
    return None


def _held(broker: Any, symbol: str) -> float:
    """Signed quantity. Uses the full list, which raises rather than say "none" on an error."""
    return sum(p.quantity if p.side == OrderSide.BUY else -p.quantity
               for p in broker.get_positions() if p.symbol == symbol)


def _wait(what: Callable[[], bool], sleep: Callable[[float], None], seconds: int = 30) -> bool:
    for _ in range(seconds):
        if what():
            return True
        sleep(1)
    return what()


def _rests(broker: Any, symbol: str, want: list[tuple[float, str]],
           sleep: Callable[[float], None], price: float | None = None) -> bool:
    """Whether the open orders become ``want``. Alpaca's list may lag an order a little."""
    return _wait(lambda: _resting(broker, symbol) == want and (
        price is None or {o.stop_price for o in broker.get_open_orders(symbol)} == {price}),
        sleep, 10)


def _clean_up(broker: Any, symbol: str, sleep: Callable[[float], None]) -> bool:
    """
    Cancel this symbol's orders and flatten it, even if the guard under test failed.
    Keeps trying for about three minutes: after a lost answer the broker takes no
    new order for the symbol for two.
    """
    give_up = time.monotonic() + CLEAN_UP_SECONDS
    for _ in range(CLEAN_UP_SECONDS // 5):
        try:
            broker.settle_unknown()
            for order in broker.get_open_orders(symbol):
                broker.cancel_order(order.order_id)
            _wait(lambda: not _resting(broker, symbol), sleep, 10)
            held = _held(broker, symbol)
            if held:
                side = OrderSide.SELL if held > 0 else OrderSide.BUY
                broker.submit_order(Order(symbol, side, abs(held)))
                _wait(lambda: _held(broker, symbol) == 0, sleep, 10)
            if not _resting(broker, symbol) and not _held(broker, symbol):
                return True
        except Exception as exc:  # noqa: BLE001 - try again, then tell the person
            print(f"      cleaning up, trying again: {exc}")
        if time.monotonic() > give_up:
            break
        sleep(5)
    return False


def _check_lasting(broker: Any, symbol: str, stop: float, expect: Callable[..., None],
                   sleep: Callable[[float], None]) -> None:
    """The engine's lasting stops, and the rules of Alpaca's that they rely on."""
    both = [(0.2, "day"), (1.0, "gtc")]
    broker.sync_protective_stops({symbol: stop})
    expect(_rests(broker, symbol, both, sleep),
           "Alpaca takes a lasting stop on the whole share next to a day stop on the part",
           _resting(broker, symbol))
    ends = _lasting_until(broker, symbol)
    expect(ends is not None and ends - datetime.now(UTC) > alpaca.STOP_RENEW_AFTER,
           f"Alpaca keeps a lasting stop for more than {alpaca.STOP_RENEW_AFTER.days} days", ends)
    again = broker.sync_protective_stops({symbol: stop})
    expect(again == 0, "unchanged stops are left alone", f"{again} placed again")
    moved = round(stop * 1.02, 2)
    broker.sync_protective_stops({symbol: moved})
    expect(_rests(broker, symbol, both, sleep, moved),
           "moving the stop replaces both, never doubles them", _resting(broker, symbol))
    broker._day_stops = False
    broker.sync_protective_stops({symbol: moved})
    broker._day_stops = True
    expect(_wait(lambda: not _resting(broker, symbol), sleep),
           "switching stops off cancels both", _resting(broker, symbol))


def _check_emergency_stop(broker: Any, symbol: str, price: float, started: datetime,
                          expect: Callable[..., None], sleep: Callable[[float], None]) -> None:
    """The real kill switch, with the failure that once made it sell nothing."""
    engine = DecisionEngine(broker=broker, signal_generators={}, risk_params=RiskParameters(),
                            config=EngineConfig(primary_timeframe=TimeFrame.D1),
                            initial_capital=1000.0)

    def kill() -> bool:
        def finished() -> bool:
            engine.retry_closes()
            return not engine.flattening

        engine.kill("paper account check")
        return _wait(finished, sleep)

    def no_answer(_symbol: str) -> Any:
        raise ConnectionError("no answer (made to fail by this check)")

    lookup = broker._api.get_open_position
    broker._api.get_open_position = no_answer
    try:
        done = kill()
    finally:
        broker._api.get_open_position = lookup
    expect(done and _wait(lambda: not _held(broker, symbol) and not _resting(broker, symbol),
                          sleep, 10),
           "the emergency stop sells everything, even when Alpaca does not answer one question",
           (_held(broker, symbol), _resting(broker, symbol)))

    def sold() -> list[float]:
        return [o.filled_qty for o in broker.get_recent_orders(started)
                if o.symbol == symbol and o.side == OrderSide.SELL and o.filled_qty]

    expect(_wait(lambda: [round(q, 9) for q in sold()] == [QUANTITY], sleep, 10),
           "it sold once, and exactly what was held", sold())

    try:
        lookup(symbol)
        answer: object = "a position"
    except Exception as exc:  # noqa: BLE001 - the wording is what is checked
        answer = exc
    expect(isinstance(answer, Exception) and alpaca._says_no_position(answer),
           "Alpaca's answer for 'nothing held' is the one the engine knows", answer)

    waiting = Order(symbol, OrderSide.BUY, 1, OrderType.LIMIT, limit_price=round(price / 2, 2))
    broker.submit_order(waiting)
    before = _wait(lambda: bool(_resting(broker, symbol)), sleep, 10)
    expect(before and kill() and _wait(
               lambda: not _resting(broker, symbol), sleep, 10),
           "the emergency stop cancels a buy that is still waiting",
           (before, _resting(broker, symbol)))


def check(broker: Any, symbol: str = "F", sleep: Callable[[float], None] = time.sleep) -> bool:
    """Run every check on a connected broker. True when all passed and nothing is left."""
    failures: list[str] = []
    started = datetime.now(UTC) - timedelta(minutes=1)     # the two clocks may differ a little

    def expect(ok: bool, what: str, detail: object = "") -> None:
        print(f"{'PASS' if ok else 'FAIL'}  {what}" + ("" if ok else f"  (got {detail})"))
        if not ok:
            failures.append(what)

    if broker._base_url != alpaca.PAPER_URL:
        print(f"Refusing: {broker._base_url} is not the Alpaca paper account.")
        return False
    if not broker._api.get_clock().is_open:
        print("Refusing: the US market is closed. Run this while it is open.")
        return False
    if broker.get_positions() or broker.get_open_orders():
        print("Refusing: the account has positions or open orders. Use an empty paper "
              "account with the engine stopped.")
        return False
    price = broker.get_latest_price(symbol)
    if price > MAX_PRICE:
        print(f"Refusing: {symbol} costs ${price:.2f}; pick one under ${MAX_PRICE:.0f}.")
        return False

    stop = round(price * 0.8, 2)                        # far enough not to fill
    folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    store = TcaStore(url=f"sqlite:///{Path(folder.name) / 'cost.db'}", book="check")
    log = CostLog(store, default_quotes(broker))
    try:
        buy = Order(symbol, OrderSide.BUY, QUANTITY)
        buy.expected_price = price
        broker.submit_order(buy)
        log.observe(buy)

        def filled() -> bool:
            now = broker.get_order_status(buy.order_id)
            buy.status, buy.filled_qty, buy.filled_price = (
                now.status, now.filled_qty, now.filled_price)
            return now.status == OrderStatus.FILLED

        if not _wait(filled, sleep):
            expect(False, "the buy fills", buy.status)
            return False
        log.observe(buy)
        log.flush()
        rows = store.recent()
        expect(len(rows) == 1 and rows[0]["price"] == buy.filled_price
               and abs(rows[0]["quantity"] - QUANTITY) < 1e-9
               and rows[0]["arrival_mid"] == price,
               "the cost record matches the fill", rows)

        day = [(QUANTITY, "day")]
        broker.sync_protective_stops({symbol: stop})
        expect(_rests(broker, symbol, day, sleep), "a stop-loss rests at Alpaca",
               _resting(broker, symbol))
        again = broker.sync_protective_stops({symbol: stop})
        expect(again == 0, "an unchanged stop is left alone", f"{again} placed again")
        moved = round(stop * 1.02, 2)
        broker.sync_protective_stops({symbol: moved})
        expect(_rests(broker, symbol, day, sleep, moved),
               "moving the stop replaces it, never doubles it", _resting(broker, symbol))

        try:
            broker.submit_order(Order(symbol, OrderSide.SELL, QUANTITY + 1))
            expect(False, "a sale of more than is held is refused", "it was sent")
        except OrderRejectedError:
            expect(_held(broker, symbol) == QUANTITY,
                   "a sale of more than is held is refused", _held(broker, symbol))

        broker.sync_protective_stops({})
        expect(_wait(lambda: not _resting(broker, symbol), sleep),
               "a stop that is no longer wanted is cancelled", _resting(broker, symbol))
        broker._lasting_stops = True        # for the rest of the check, the sale included
        _check_lasting(broker, symbol, stop, expect, sleep)
        broker.sync_protective_stops({symbol: stop})
        _check_emergency_stop(broker, symbol, price, started, expect, sleep)
    except Exception as exc:  # noqa: BLE001 - report it, then clean up
        expect(False, "no unexpected error", f"{type(exc).__name__}: {exc}")
    finally:
        clean = _clean_up(broker, symbol, sleep)
        expect(clean, "nothing is left open or held")
        if not clean:
            print(f"!! {symbol} may still be held, with no stop. Check {symbol} on the Alpaca paper dashboard and close it by hand.")
        store.engine.dispose()
        folder.cleanup()
    return not failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run", action="store_true", help="place the paper orders")
    parser.add_argument("--symbol", default="F")
    args = parser.parse_args(argv)
    if not args.run:
        print(__doc__)
        return 0
    from trading_ai.main import _load_env_file

    _load_env_file()
    logger.remove()
    logger.add(sys.stdout, level="WARNING", format="      log: {message}")
    try:
        broker = alpaca.AlpacaBroker(day_stops=True, lasting_stops=False,
                                     bracket_orders=False)
    except AuthenticationError:
        print("Refusing: no Alpaca paper keys are saved here. Run setup.ps1 first.")
        return 1
    if broker._base_url != alpaca.PAPER_URL:            # before any request
        print(f"Refusing: {broker._base_url} is not the Alpaca paper account.")
        return 1
    try:
        broker.connect()
        passed = check(broker, args.symbol.upper())
    except Exception as exc:  # noqa: BLE001 - check() has already cleaned up after itself
        print(f"FAIL  Alpaca can't be used: {type(exc).__name__}: {exc}")
        return 1
    print("ALL PASSED" if passed else "NOT PASSED: send these lines back")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
