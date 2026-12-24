"""
What each order was expected to cost, and what it did.

For market orders sent straight to the broker (smart execution off), one row per
order goes into the same ``execution_tca`` table smart execution writes:

* ``arrival_mid``  the price the engine had when it decided (the signal's price;
  for a sale, the position's mark)
* ``slice_mid``    the market's mid quote taken just after the order went out
* ``price``        the fill, so ``slippage_bps`` is the cost against the decision
  and ``slice_slippage_bps`` the cost against the market at the time of sending

So ``/api/v1/tca/summary`` compares real fills with the replay's assumption.

Nothing here can delay an order: the engine only drops a note on a queue, after
the order is at the broker, and one background thread does the quote request and
the database write. A full queue or an error loses the row, never the order. If
only the quote fails, the row is kept with ``quote_source`` "none" and left out of
the spread and at-send averages.
Not covered: stops resting at the broker, orders still open at a restart,
kill-switch sales (nothing may slow the kill), and sales whose answer from the
broker was lost (those two have no expected price).
"""

from __future__ import annotations

import queue
import threading
from dataclasses import dataclass
from datetime import UTC, datetime

from loguru import logger

from trading_ai.core.models import Order, OrderSide, OrderType
from trading_ai.execution.quotes import Quote, QuoteSource
from trading_ai.execution.tca import TcaFill, TcaStore, slippage_bps

MAX_QUEUED = 1000
MAX_PENDING = 500


@dataclass(frozen=True, slots=True)
class _Seen:
    """A copy of an order's state: the engine keeps changing the object."""

    order_id: str
    client_id: str | None
    symbol: str
    side: OrderSide
    expected: float | None
    complete: bool
    filled_qty: float
    filled_price: float | None
    commission: float
    at: datetime


@dataclass(slots=True)
class _Pending:
    client_id: str
    expected: float
    quote: Quote
    sent: datetime


class CostLog:
    def __init__(self, store: TcaStore, quotes: QuoteSource) -> None:
        self._store = store
        self._quotes = quotes
        self._queue: queue.Queue[_Seen] = queue.Queue(MAX_QUEUED)
        self._pending: dict[str, _Pending] = {}     # order id -> waiting for its fill
        threading.Thread(target=self._run, name="cost-log", daemon=True).start()

    def observe(self, order: Order) -> None:
        """Note an order's latest state. Returns at once and never raises."""
        try:
            if order.order_type != OrderType.MARKET:
                return
            self._queue.put_nowait(_Seen(
                order.order_id, order.client_id, order.symbol, order.side,
                order.expected_price, order.is_complete, float(order.filled_qty or 0.0),
                order.filled_price, float(order.commission or 0.0), datetime.now(UTC)))
        except Exception as exc:  # noqa: BLE001 - recording must never reach the order
            logger.warning(f"Cost log skipped {order.symbol}: {type(exc).__name__}")

    def flush(self) -> None:
        """Wait until everything noted so far is handled (tests, shutdown)."""
        self._queue.join()

    def _run(self) -> None:
        while True:
            seen = self._queue.get()
            try:
                self._handle(seen)
            except Exception as exc:  # noqa: BLE001 - one bad row must not stop the log
                logger.warning(f"Cost log could not record {seen.symbol}: {exc}")
            finally:
                self._queue.task_done()

    def _quote(self, symbol: str, expected: float) -> Quote:
        """A failed price request must not lose the fill's row."""
        try:
            return self._quotes.get(symbol)
        except Exception as exc:  # noqa: BLE001 - any broker or data error
            logger.warning(f"Cost log has no quote for {symbol}: {type(exc).__name__}")
            return Quote(symbol, expected, expected, datetime.now(UTC), source="none")

    def _handle(self, seen: _Seen) -> None:
        pending = self._pending.get(seen.order_id)
        if pending is None:
            # Only orders the engine itself priced: ones re-read from the broker have none.
            if seen.expected is None or not seen.expected > 0:
                return
            pending = _Pending(seen.client_id or seen.order_id, seen.expected,
                               self._quote(seen.symbol, seen.expected), seen.at)
            self._pending[seen.order_id] = pending
            while len(self._pending) > MAX_PENDING:
                del self._pending[next(iter(self._pending))]
        if not seen.complete:
            return
        del self._pending[seen.order_id]
        price = seen.filled_price
        if price is None or seen.filled_qty <= 0:
            return                                    # cancelled or rejected: no cost
        sign = 1.0 if seen.side == OrderSide.BUY else -1.0
        self._store.record(TcaFill(
            book=self._store.book, parent_client_id=pending.client_id,
            child_client_id=pending.client_id, broker_order_id=seen.order_id,
            symbol=seen.symbol, side=seen.side.value, kind="market", slice_no=1,
            quantity=seen.filled_qty, price=price, commission=seen.commission,
            arrival_mid=pending.expected, arrival_bid=pending.quote.bid,
            arrival_ask=pending.quote.ask, quote_source=pending.quote.source,
            slice_mid=pending.quote.mid, spread_bps=round(pending.quote.spread_bps, 4),
            slippage_bps=round(slippage_bps(seen.side, price, pending.expected), 4),
            slice_slippage_bps=round(slippage_bps(seen.side, price, pending.quote.mid), 4),
            cost_usd=round(sign * (price - pending.expected) * seen.filled_qty
                           + seen.commission, 6),
            latency_s=max(0.0, (seen.at - pending.sent).total_seconds())))
