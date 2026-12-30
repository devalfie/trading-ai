"""
trading_ai.storage.recorder
===========================
``TradeRecorder`` connects the running engine to ``TradingStore``.

- It listens for ``OrderEvent`` on the event bus and saves each order.
- Whenever an order's ``filled_qty`` grows, it records a fill for the new
  quantity. Fills are derived from order updates (not from ``FillEvent``) so
  the same code works for the paper broker, which fills instantly, and for
  Alpaca, where fills arrive later and are picked up by ``sync()``.
- Fills feed an average-cost ledger per symbol. A fill that reduces or flips
  a position closes a round trip and writes a row to ``trades``.
- ``sync(broker)`` runs once per engine cycle: it re-checks unfinished orders
  with the broker, then saves current positions and a balance snapshot.

Persistence errors are logged and swallowed: a database problem must never
stop the trading loop or block an emergency stop.
"""

from __future__ import annotations

import hashlib
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from loguru import logger

from trading_ai.brokers.base import AbstractBroker
from trading_ai.core.events import AnyEvent, EventBus, OrderEvent
from trading_ai.core.models import Order, OrderSide, OrderStatus, OrderType, Position
from trading_ai.storage.store import TradingStore, utc

_EPS = 1e-9
SPLIT_PREFIX = "split:"    # order ids of stock-split book entries


@dataclass(slots=True)
class _Lot:
    """The open position the ledger is tracking for one symbol."""
    side: str                 # "buy" (long) or "sell" (short)
    quantity: float
    avg_price: float
    opened_at: datetime
    commission: float         # entry commission not yet charged to a trade
    signal_id: str | None


def is_split(fill: dict[str, Any]) -> bool:
    return str(fill.get("order_id") or "").startswith(SPLIT_PREFIX)


def _split_id(symbol: str, ex_date: date) -> str:
    return f"{SPLIT_PREFIX}{symbol}:{ex_date.isoformat()}"


class TradeLedger:
    """
    Pairs fills into round-trip trades using the average-cost method.

    GUESS: average cost (not FIFO lots) because that is how both the paper
    broker and Alpaca report ``avg_entry_price``, so stored trades match what
    the broker shows. Entry commission is charged to trades pro rata to the
    quantity closed.
    """

    def __init__(self) -> None:
        self.lots: dict[str, _Lot] = {}

    def apply(self, fill: dict[str, Any]) -> list[dict[str, Any]]:
        """Apply one fill; return the trades (0 or 1) it closed."""
        sym, side = fill["symbol"], fill["side"]
        qty, price = float(fill["quantity"]), float(fill["price"])
        commission = float(fill.get("commission") or 0.0)
        ts = utc(fill["timestamp"]) or datetime.now(UTC)
        lot = self.lots.get(sym)
        closed: list[dict[str, Any]] = []

        if is_split(fill):  # ``quantity`` is the change in share count, at no cost
            if lot is not None and lot.quantity + qty > _EPS:
                total = lot.quantity + qty
                lot.avg_price *= lot.quantity / total
                lot.quantity = total
            return closed

        if lot is None or lot.quantity <= _EPS:
            self.lots[sym] = _Lot(side, qty, price, ts, commission, fill.get("signal_id"))
            return closed

        if side == lot.side:  # adding to the position
            total = lot.quantity + qty
            lot.avg_price = (lot.avg_price * lot.quantity + price * qty) / total
            lot.quantity = total
            lot.commission += commission
            return closed

        # Opposite side: close some or all of the lot.
        close_qty = min(qty, lot.quantity)
        entry_comm = lot.commission * (close_qty / lot.quantity)
        exit_comm = commission * (close_qty / qty)
        direction = 1.0 if lot.side == OrderSide.BUY.value else -1.0
        gross = (price - lot.avg_price) * close_qty * direction
        total_comm = entry_comm + exit_comm
        closed.append({
            "symbol": sym,
            "side": lot.side,
            "quantity": close_qty,
            "entry_price": lot.avg_price,
            "exit_price": price,
            "entry_time": lot.opened_at,
            "exit_time": ts,
            "commission": total_comm,
            "slippage": 0.0,   # already inside the fill prices
            "gross_pnl": gross,
            "net_pnl": gross - total_comm,
            "signal_id": lot.signal_id,
            "exit_order_id": fill.get("order_id"),
        })
        lot.quantity -= close_qty
        lot.commission -= entry_comm

        remainder = qty - close_qty
        if lot.quantity <= _EPS:
            del self.lots[sym]
            if remainder > _EPS:  # position flipped: the rest opens a new lot
                self.lots[sym] = _Lot(side, remainder, price, ts,
                                      commission - exit_comm, fill.get("signal_id"))
        return closed


class TradeRecorder:
    """Saves engine activity to a ``TradingStore``. See module docstring."""

    def __init__(self, store: TradingStore, *, broker_name: str, mode: str,
                 book: str | None = None, run_id: str | None = None) -> None:
        self.store = store
        self.broker_name = broker_name
        self.mode = mode
        self.run_id = run_id or uuid.uuid4().hex
        # Paper broker restarts from scratch each run, so its book is the run.
        self.book = book or f"run:{self.run_id}"
        self._lock = threading.Lock()
        self.ledger = TradeLedger()
        self._restated: dict[str, float] = {}   # split seen at the broker only
        self._started_at = datetime.now(UTC)
        # Told of every order state saved; must return at once (cost_log).
        self.observers: list[Callable[[Order], None]] = []
        self._replay_ledger()

    # ── Lifecycle ───────────────────────────────────────────

    def start(self, symbols: list[str], initial_capital: float | None,
              event_bus: EventBus | None = None) -> None:
        # The first write of a run. Raises, unlike the later ones: an engine that can't
        # save anything must not start.
        self.store.start_run(self.run_id, self.broker_name, self.mode,
                             self.book, symbols, initial_capital)
        if event_bus is not None:
            event_bus.register(OrderEvent, self._on_order_event)

    def stop(self, broker: AbstractBroker | None = None) -> None:
        if broker is not None:
            self.sync(broker)
        self._safe(self.store.end_run, self.run_id)

    def _replay_ledger(self) -> None:
        """
        Rebuild open lots from this book's stored fills (survives restarts). Raises if
        they can't be read: half a ledger would pass for the account's real positions.
        """
        for f in self.store.fills_for_book(self.book):
            self.ledger.apply(f)

    # ── Event handling ──────────────────────────────────────

    def _on_order_event(self, event: AnyEvent) -> None:
        if isinstance(event, OrderEvent) and event.order is not None:
            self.record_order(event.order)

    def record_order(self, order: Order) -> None:
        """Save an order and any newly filled quantity as a fill (and maybe a trade)."""
        self._safe(self._record_order, order)
        for observer in self.observers:
            self._safe(observer, order)

    def _record_order(self, order: Order) -> None:
        now = datetime.now(UTC)
        with self._lock, self.store.engine.begin() as conn:
            prev = self.store.get_order(order.order_id, conn=conn)
            prev_qty = float(prev["filled_qty"]) if prev else 0.0
            prev_px = prev["filled_price"] if prev else None
            prev_comm = float(prev["commission"]) if prev else 0.0

            self.store.upsert_order(conn, {
                "order_id": order.order_id,
                "run_id": prev["run_id"] if prev else self.run_id,
                "book": prev["book"] if prev else self.book,
                "broker": self.broker_name,
                "mode": self.mode,
                "symbol": order.symbol,
                "side": order.side.value,
                "order_type": order.order_type.value,
                "quantity": order.quantity,
                "limit_price": order.limit_price,
                "stop_price": order.stop_price,
                "time_in_force": order.time_in_force,
                "status": order.status.value,
                "filled_qty": order.filled_qty or 0.0,
                "filled_price": order.filled_price,
                "commission": order.commission or 0.0,
                "slippage": order.slippage or 0.0,
                # Orders re-read from the broker don't carry our metadata.
                "signal_id": order.signal_id or (prev["signal_id"] if prev else None),
                "notes": order.notes or (prev["notes"] if prev else ""),
                "client_id": order.client_id or (prev["client_id"] if prev else None),
                "strategy_id": order.strategy_id or (prev.get("strategy_id") if prev else None),
                "submitted_at": utc(order.submitted_at),
                "filled_at": utc(order.filled_at),
                "created_at": prev["created_at"] if prev else now,
                "updated_at": now,
            })

            new_qty = float(order.filled_qty or 0.0)
            delta = new_qty - prev_qty
            if delta <= _EPS or order.filled_price is None:
                return

            # filled_price is the average over all fills so far: back out the
            # price of just the new quantity.
            if prev_px is not None and prev_qty > _EPS:
                price = (order.filled_price * new_qty - float(prev_px) * prev_qty) / delta
            else:
                price = float(order.filled_price)

            filled_at = self.store.free_fill_time(
                conn, self.book, order.symbol, utc(order.filled_at) or now)
            fill = {
                "fill_id": f"{order.order_id}:{new_qty:.8f}",
                "order_id": order.order_id,
                "run_id": self.run_id,
                "book": self.book,
                "broker": self.broker_name,
                "symbol": order.symbol,
                "side": order.side.value,
                "quantity": delta,
                "price": price,
                "commission": max((order.commission or 0.0) - prev_comm, 0.0),
                "strategy_id": order.strategy_id or (prev.get("strategy_id") if prev else None),
                "timestamp": filled_at,
            }
            # The broker restated the shares before the feed listed the split, and
            # they are being closed: restate the lot first, or the extra shares
            # would be booked as a short at a false profit or loss.
            lot = self.ledger.lots.get(order.symbol)
            factor = self._restated.get(order.symbol)
            if factor is not None and lot is not None and lot.side != order.side.value:
                at = filled_at - timedelta(microseconds=1)
                self._insert_split(conn, self._restated_id(order.symbol, at.date()),
                                   order.symbol, factor, at)
                del self._restated[order.symbol]

            self.store.insert_fill(conn, fill)

            for t in self.ledger.apply({**fill, "signal_id": order.signal_id}):
                self.store.insert_trade(conn, {
                    "trade_id": f"{fill['fill_id']}:close",
                    "run_id": self.run_id,
                    "book": self.book,
                    "broker": self.broker_name,
                    "mode": self.mode,
                    "notes": order.notes,
                    **t,
                })
                logger.info(f"Trade closed: {t['symbol']} {t['quantity']:g} "
                            f"net P&L {t['net_pnl']:+.2f}")

    # ── Reconciliation helpers ──────────────────────────────

    def expected_positions(self) -> dict[str, float]:
        """Signed positions implied by this book's recorded fills."""
        with self._lock:
            return {sym: (lot.quantity if lot.side == OrderSide.BUY.value else -lot.quantity)
                    for sym, lot in self.ledger.lots.items()}

    def knows_order(self, order_id: str) -> bool:
        try:
            return self.store.get_order(order_id) is not None
        except Exception:  # noqa: BLE001
            return True  # can't tell — don't re-insert

    # ── Income ──────────────────────────────────────────────

    def record_income(self, source: str, amount: float) -> None:
        """Interest or a dividend credited to the account, so it isn't read as trading."""
        self._safe(lambda: self.store.record_income(
            run_id=self.run_id, book=self.book, source=source, amount=amount))

    def interest_earned(self) -> float:
        """Interest this book has been paid (the credits; sweep costs are not included)."""
        try:
            rows = self.store.income_rows(self.book, source="interest")
        except Exception as exc:  # noqa: BLE001 - a display figure must not stop start-up
            logger.error(f"Could not read past interest: {exc}")
            return 0.0
        return sum(max(float(r["amount"]), 0.0) for r in rows)

    # ── Stock splits ────────────────────────────────────────

    def snapshot(self, broker: AbstractBroker) -> None:
        """Save positions and balances now (a restart restores from these)."""
        self._safe(self._snapshot, broker)

    def open_lots(self) -> dict[str, _Lot]:
        with self._lock:
            return dict(self.ledger.lots)

    def has_split(self, symbol: str, ex_date: date) -> bool:
        return self.store.get_order(self._split_order_id(symbol, ex_date)) is not None

    def _split_order_id(self, symbol: str, ex_date: date) -> str:
        book = hashlib.sha1(self.book.encode()).hexdigest()[:8]
        return f"{_split_id(symbol, ex_date)}:{book}"

    def record_split(self, symbol: str, ex_date: date, ratio: float) -> None:
        """
        Save a split as an order and a zero-price fill for the extra (or removed)
        shares, so the ledger, reconciliation and reports agree after a restart.
        Raises if it can't be saved: the caller has already moved the shares.
        """
        at = datetime(ex_date.year, ex_date.month, ex_date.day, tzinfo=UTC)  # before the open
        with self._lock, self.store.engine.begin() as conn:
            self._insert_split(conn, self._split_order_id(symbol, ex_date), symbol, ratio, at)
            self._restated.pop(symbol, None)     # or a sale now would restate twice

    def note_restatement(self, symbol: str, factor: float | None) -> None:
        """The broker shows ``factor`` times the recorded shares at 1/``factor`` the price
        (``None``: it no longer does). Used if they are closed before the split is listed."""
        with self._lock:
            if factor is None:
                self._restated.pop(symbol, None)
            else:
                self._restated[symbol] = factor

    def restated_since(self, symbol: str, day: date) -> bool:
        """True if a sale on or after ``day`` restated the lot now open.

        A position bought after that sale is a new one, already in new shares."""
        lot = self.open_lots().get(symbol)
        if lot is None:
            return False
        today = datetime.now(UTC).date()
        rows = (self.store.get_order(self._restated_id(symbol, day + timedelta(days=n)))
                for n in range((today - day).days + 1))
        return any(row is not None and (at := utc(row["created_at"])) is not None
                   and at > lot.opened_at for row in rows)

    def awaiting_split(self, symbol: str, since: date) -> bool:
        """A sale restated this lot and the split feed has not caught up yet."""
        if not self.restated_since(symbol, since):
            return False
        today = datetime.now(UTC).date()
        return not any(self.has_split(symbol, since + timedelta(days=n))
                       for n in range((today - since).days + 1))

    def _restated_id(self, symbol: str, day: date) -> str:
        return f"{self._split_order_id(symbol, day)}:sold"

    def _insert_split(self, conn: Any, order_id: str, symbol: str, ratio: float,
                      at: datetime) -> None:
        lot = self.ledger.lots.get(symbol)
        if lot is None:
            return
        delta = lot.quantity * (ratio - 1)
        common = {"order_id": order_id, "run_id": self.run_id, "book": self.book,
                  "broker": self.broker_name, "symbol": symbol, "side": lot.side}
        self.store.upsert_order(conn, {
            **common, "mode": self.mode, "order_type": OrderType.MARKET.value,
            "quantity": delta, "limit_price": None, "stop_price": None,
            "time_in_force": "day", "status": OrderStatus.FILLED.value,
            "filled_qty": delta, "filled_price": 0.0, "commission": 0.0, "slippage": 0.0,
            "signal_id": None, "notes": f"stock split {ratio:g}-for-1", "client_id": None,
            "strategy_id": None, "submitted_at": at, "filled_at": at,
            "created_at": at, "updated_at": datetime.now(UTC),
        })
        fill = {**common, "fill_id": order_id, "quantity": delta, "price": 0.0,
                "commission": 0.0, "strategy_id": None, "timestamp": at}
        self.store.insert_fill(conn, fill)
        self.ledger.apply(fill)

    # ── Periodic sync ───────────────────────────────────────

    def sync(self, broker: AbstractBroker) -> None:
        """Refresh unfinished orders, then save positions and a balance snapshot."""
        self._adopt_external_fills(broker)
        self._adopt_open_orders(broker)
        try:
            pending = self.store.open_orders(self.book)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"Could not read open orders: {exc}")
            pending = []
        for row in pending:
            try:
                self.record_order(broker.get_order_status(row["order_id"]))
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"Order {row['order_id']} status check failed: {exc}")

        self._safe(self._snapshot, broker)

    def _adopt_open_orders(self, broker: AbstractBroker) -> None:
        """Save resting orders (e.g. stops at the broker) so their fills are followed."""
        try:
            resting = [o for o in broker.get_open_orders() if o.order_type == OrderType.STOP]
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Could not list open broker orders: {exc}")
            return
        for order in resting:
            if not self.knows_order(order.order_id):
                self.record_order(order)

    def _adopt_external_fills(self, broker: AbstractBroker) -> None:
        """
        Record filled orders the engine didn't place (bracket stop/target legs,
        trades made by hand on the broker's site) so the ledger, trade history
        and reconciliation stay in step with the broker.
        """
        try:
            recent = broker.get_recent_orders(self._started_at)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Could not list recent broker orders: {exc}")
            return
        for order in recent:
            if (order.filled_qty or 0) > _EPS and not self.knows_order(order.order_id):
                logger.info(f"Recording broker-side fill: {order.side.value} "
                            f"{order.filled_qty:g} {order.symbol} ({order.order_id})")
                self.record_order(order)

    def _snapshot(self, broker: AbstractBroker) -> None:
        acct = broker.get_account()
        positions = broker.get_positions()
        unrealised = sum(p.unrealised_pnl for p in positions)
        self.store.replace_positions(self.book, self.broker_name, [
            {
                "symbol": p.symbol,
                "side": p.side.value,
                "quantity": p.quantity,
                "avg_entry_price": p.avg_entry_price,
                "last_price": p.last_price,
                "market_value": p.market_value,
                "unrealised_pnl": p.unrealised_pnl,
                "opened_at": utc(p.opened_at),
            }
            for p in positions
        ])
        self.store.record_balance(
            run_id=self.run_id, book=self.book, broker=self.broker_name,
            account_id=acct.account_id, cash=acct.cash, equity=acct.equity,
            buying_power=acct.buying_power, currency=acct.currency,
            unrealised_pnl=unrealised, open_positions=len(positions),
        )

    # ── Helpers ─────────────────────────────────────────────

    @staticmethod
    def _safe(fn: Any, *args: Any) -> None:
        try:
            fn(*args)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"Trade history write failed ({getattr(fn, '__name__', fn)}): {exc}")


def restore_paper_account(store: TradingStore, book: str, broker: Any) -> bool:
    """
    Load the last saved cash and positions of a persistent paper ``book``
    into a PaperBroker. Returns False when the book has no saved state yet
    (first run), leaving the broker's starting capital untouched.
    """
    bal = store.latest_balance(book)
    if bal is None:
        return False
    positions = [
        Position(
            symbol=row["symbol"],
            side=OrderSide(row["side"]),
            quantity=float(row["quantity"]),
            avg_entry_price=float(row["avg_entry_price"]),
            last_price=float(row["last_price"]) if row.get("last_price") else None,
            opened_at=row.get("opened_at"),
        )
        for row in store.current_positions(book)
    ]
    broker.restore_state(float(bal["cash"]), positions)
    return True
