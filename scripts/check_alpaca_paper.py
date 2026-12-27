"""
Check the stops and the cost record against the real Alpaca **paper** account.

    python scripts/check_alpaca_paper.py            # says what it would do
    python scripts/check_alpaca_paper.py --run      # during US market hours

Stop the engine first. The account must hold nothing and have no open orders:
the stop sync cancels stops for anything it was not told about. It buys 1.2
shares of a cheap stock (--symbol, default F) and, whatever happens, cancels its
orders and sells what it bought. Exit code 0 means every check passed.

Lasting stops are switched on for the check only, so the account can be tried
before TRADING_ALPACA_LASTING_STOPS is set. Splits can't be checked here: Alpaca
does not apply them to paper accounts.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from trading_ai.brokers import alpaca
from trading_ai.core.exceptions import OrderRejectedError
from trading_ai.core.models import Order, OrderSide, OrderStatus
from trading_ai.execution.cost_log import CostLog
from trading_ai.execution.quotes import default_quotes
from trading_ai.execution.tca import TcaStore

QUANTITY = 1.2           # one whole share and a part
MAX_PRICE = 50.0         # keeps the whole check under about $60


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


def _clean_up(broker: Any, symbol: str, sleep: Callable[[float], None]) -> bool:
    """Cancel this symbol's orders and flatten it, even if the guard under test failed."""
    for _ in range(3):
        try:
            for order in broker.get_open_orders(symbol):
                broker.cancel_order(order.order_id)
            _wait(lambda: not _resting(broker, symbol), sleep)
            held = _held(broker, symbol)
            if held:
                side = OrderSide.SELL if held > 0 else OrderSide.BUY
                broker.submit_order(Order(symbol, side, abs(held)))
                _wait(lambda: _held(broker, symbol) == 0, sleep)
            if not _resting(broker, symbol) and not _held(broker, symbol):
                return True
        except Exception as exc:  # noqa: BLE001 - try again, then tell the person
            print(f"      clean-up attempt failed: {exc}")
            sleep(2)
    return False


def check(broker: Any, symbol: str = "F", sleep: Callable[[float], None] = time.sleep) -> bool:
    """Run every check on a connected broker. True when all passed and nothing is left."""
    failures: list[str] = []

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

        broker.sync_protective_stops({symbol: stop})
        both = [(0.2, "day"), (1.0, "gtc")]
        expect(_resting(broker, symbol) == both,
               "a lasting stop on the whole share and a day stop on the part are both accepted",
               _resting(broker, symbol))
        ends = _lasting_until(broker, symbol)
        expect(ends is not None and ends - datetime.now(UTC) > alpaca.STOP_RENEW_AFTER,
               "Alpaca keeps the lasting stop for longer than the engine takes to renew it", ends)
        again = broker.sync_protective_stops({symbol: stop})
        expect(again == 0, "unchanged stops are left alone", f"{again} placed again")

        moved = round(stop * 1.02, 2)
        broker.sync_protective_stops({symbol: moved})
        prices = {o.stop_price for o in broker.get_open_orders(symbol)}
        expect(_resting(broker, symbol) == both and prices == {moved},
               "moving the stop replaces both, never doubles them",
               (_resting(broker, symbol), prices))

        broker._day_stops = False
        broker.sync_protective_stops({symbol: moved})
        broker._day_stops = True
        expect(_wait(lambda: not _resting(broker, symbol), sleep),
               "switching stops off cancels both", _resting(broker, symbol))
        broker.sync_protective_stops({symbol: stop})

        try:
            broker.submit_order(Order(symbol, OrderSide.SELL, QUANTITY + 1))
            expect(False, "a sale of more than is held is refused", "it was sent")
        except OrderRejectedError:
            expect(_held(broker, symbol) == QUANTITY,
                   "a sale of more than is held is refused", _held(broker, symbol))

        broker.sync_protective_stops({symbol: stop})   # the refused sale released them
        expect(sum(q for q, _ in _resting(broker, symbol)) == QUANTITY,
               "the stops are back after the refused sale", _resting(broker, symbol))

        broker.close_position(symbol)
        expect(_wait(lambda: _held(broker, symbol) == 0, sleep),
               "closing cancels the stops and sells", _held(broker, symbol))
    except Exception as exc:  # noqa: BLE001 - report it, then clean up
        expect(False, "no unexpected error", f"{type(exc).__name__}: {exc}")
    finally:
        print("NOTE  splits are not checked: Alpaca does not apply them to paper accounts. Its "
              "rules say a forward split adjusts a lasting sell stop and a reverse split "
              "cancels it.")
        clean = _clean_up(broker, symbol, sleep)
        expect(clean, "nothing is left open or held")
        if not clean:
            print(f"!! Check {symbol} on the Alpaca paper dashboard and close it by hand.")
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
    broker = alpaca.AlpacaBroker(day_stops=True, lasting_stops=True)
    if broker._base_url != alpaca.PAPER_URL:            # before any request
        print(f"Refusing: {broker._base_url} is not the Alpaca paper account.")
        return 1
    broker.connect()
    return 0 if check(broker, args.symbol.upper()) else 1


if __name__ == "__main__":
    sys.exit(main())
