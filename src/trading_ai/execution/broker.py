"""
trading_ai.execution.broker
===========================
``SmartExecutionBroker``: wraps the real broker and works the engine's market
orders for a better price, recording the cost of every fill.

How an engine market order (the *parent*) is worked
---------------------------------------------------
1. The arrival quote is taken (bid/ask, or last price +/- an assumed half spread).
2. Orders worth at least ``twap_min_notional`` are split into ``twap_slices``
   equal slices, ``twap_interval_s`` apart. Smaller orders are one slice.
3. Each slice is sent as a **marketable limit**: buy at ask + offset, sell at
   bid - offset, never further than ``max_slippage_bps`` from the mid. It
   usually fills at once; if not, it is cancelled after ``limit_timeout_s``
   and the rest goes out as a plain market order (``fallback=market``) or is
   dropped (``fallback=cancel``).
4. Every finished child order writes one TCA row (see :mod:`.tca`).

Only the first slice is placed inside ``submit_order``; the rest happen in
:meth:`tick`, called by the worker thread (:meth:`start`) or by a simulation,
so the engine's cycle is never blocked for a TWAP's duration.

Rules that keep the rest of the system correct
----------------------------------------------
* Child client ids are the parent's id plus ``-s<slice>`` (limit) or
  ``-s<slice>m`` (market fallback), so every fill traces back to the engine's
  order. Children are hidden from ``get_open_orders``/``get_recent_orders``;
  the parent (same object the engine holds) carries the aggregate fill and
  average price, and ``get_order_status(parent.order_id)`` returns it. The
  trade recorder therefore records each fill once, against the engine's order.
* The engine's pre-trade gate sees the parent once; children never pass it.
* ``close_position`` / ``close_all_positions`` (protective exits, kill switch)
  first stop any working order for the symbol, then go to the real broker as
  plain market orders. Safety beats cost.
* ``halted()`` (pause, kill, lost lease) stops all working orders on the next tick.
* Non-market orders, and every order when ``mode=off``, pass straight through.
"""

from __future__ import annotations

import math
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pandas as pd
from loguru import logger

from trading_ai.brokers.base import AbstractBroker, AccountInfo, AssetInfo, MarketHours
from trading_ai.core.exceptions import OrderRejectedError
from trading_ai.core.ids import new_client_id
from trading_ai.core.models import Order, OrderSide, OrderStatus, OrderType, Position, TimeFrame
from trading_ai.execution.config import ExecutionConfig
from trading_ai.execution.quotes import Quote, QuoteSource, default_quotes
from trading_ai.execution.tca import TcaFill, TcaStore, slippage_bps

_EPS = 1e-9
_CHILD_ID = re.compile(r"-s\d+m?$")


def is_child_client_id(client_id: str | None) -> bool:
    return bool(client_id) and _CHILD_ID.search(client_id or "") is not None


def split_quantity(qty: float, slices: int) -> list[float]:
    """Split ``qty`` into at most ``slices`` near-equal parts (whole shares stay whole)."""
    slices = max(1, slices)
    if float(qty).is_integer():
        q = int(qty)
        n = max(1, min(slices, q))
        base, rem = divmod(q, n)
        return [float(base + 1)] * rem + [float(base)] * (n - rem)
    piece = math.floor(qty / slices * 1e6) / 1e6
    if piece <= 0:
        return [qty]
    parts = [piece] * (slices - 1) + [round(qty - piece * (slices - 1), 9)]
    return [p for p in parts if p > _EPS]


def round_to_tick(price: float, side: OrderSide) -> float:
    """Whole cents at or above $1, 1/100 cent below; buys round up, sells down (stay marketable)."""
    tick = 0.01 if price >= 1.0 else 0.0001
    steps = price / tick
    steps = math.ceil(round(steps, 6)) if side == OrderSide.BUY else math.floor(round(steps, 6))
    return round(steps * tick, 4)


def marketable_limit(side: OrderSide, quote: Quote, cfg: ExecutionConfig) -> float:
    off, cap = cfg.limit_offset_bps / 10_000, cfg.max_slippage_bps / 10_000
    if side == OrderSide.BUY:
        price = min(quote.ask * (1 + off), quote.mid * (1 + cap))
    else:
        price = max(quote.bid * (1 - off), quote.mid * (1 - cap))
    return round_to_tick(price, side)


@dataclass
class _Child:
    order: Order
    kind: str                      # limit | market
    slice_no: int
    placed_at: datetime
    quote: Quote
    cancel_requested: bool = False
    recorded: bool = False


@dataclass
class _Job:
    parent: Order
    arrival: Quote
    arrived_at: datetime
    slices: list[float]
    next_slice: int = 0
    next_at: datetime | None = None
    current: int | None = None      # slice being worked
    current_started: datetime | None = None
    active: _Child | None = None
    children: list[_Child] = field(default_factory=list)
    done: bool = False

    def slice_filled(self, n: int) -> float:
        return sum(c.order.filled_qty or 0.0 for c in self.children if c.slice_no == n)


class SmartExecutionBroker(AbstractBroker):
    """See the module docstring. ``inner`` is the real broker."""

    def __init__(
        self,
        inner: AbstractBroker,
        config: ExecutionConfig | None = None,
        *,
        tca: TcaStore | None = None,
        quotes: QuoteSource | None = None,
        halted: Callable[[], bool] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.inner = inner
        self.config = config or ExecutionConfig(mode="smart")
        self.tca = tca
        self.quotes = quotes or default_quotes(inner, self.config.fallback_half_spread_bps)
        self.halted = halted
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.RLock()
        self._jobs: dict[str, _Job] = {}          # parent order_id -> job
        self._child_ids: set[str] = set()         # broker order ids of children
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ── Worker ───────────────────────────────────────────────

    def start(self) -> None:
        """Advance working orders every ``tick_interval_s`` on a daemon thread."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="smart-execution", daemon=True)
        self._thread.start()

    def stop(self, cancel: bool = True) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        if cancel:
            self.cancel_all("execution stopped")

    def _run(self) -> None:
        while not self._stop.wait(self.config.tick_interval_s):
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - the worker must survive one bad tick
                logger.exception(f"Smart execution tick failed: {exc}")

    def tick(self, now: datetime | None = None) -> None:
        """Advance every working order once (time-outs, fallbacks, next TWAP slice)."""
        now = now or self._clock()
        with self._lock:
            if self._is_halted():
                if any(not j.done for j in self._jobs.values()):
                    self.cancel_all("engine halted")
                return
            for job in list(self._jobs.values()):
                if not job.done:
                    self._advance(job, now)
            self._forget_finished(now)

    @property
    def working(self) -> list[Order]:
        with self._lock:
            return [j.parent for j in self._jobs.values() if not j.done]

    # ── Orders ───────────────────────────────────────────────

    def settle_unknown(self) -> list[tuple[Order, bool]]:
        settle = getattr(self.inner, "settle_unknown", None)
        return [] if settle is None else settle()

    def sync_protective_stops(self, levels: dict[str, float]) -> int:
        sync = getattr(self.inner, "sync_protective_stops", None)
        return 0 if sync is None else sync(levels)

    def submit_order(self, order: Order) -> Order:
        if not self.config.enabled or order.order_type != OrderType.MARKET or order.quantity <= 0:
            return self.inner.submit_order(order)
        now = self._clock()
        order.client_id = order.client_id or new_client_id()
        arrival = self.quotes.get(order.symbol)
        notional = order.quantity * arrival.mid
        n = self.config.twap_slices if notional >= self.config.twap_min_notional else 1
        job = _Job(parent=order, arrival=arrival, arrived_at=now,
                   slices=split_quantity(order.quantity, n), next_at=now)
        order.status = OrderStatus.SUBMITTED
        order.submitted_at = now
        with self._lock:
            self._place_limit(job, now)        # raises OrderRejectedError: nothing placed
            self._jobs[order.order_id] = job
            self._advance(job, now)
        logger.info(f"Smart execution: {order.side.value.upper()} {order.quantity:g} {order.symbol} "
                    f"in {len(job.slices)} slice(s), arrival mid {arrival.mid:.4f} "
                    f"({arrival.source}) → {order.status.value}")
        return order

    def cancel_order(self, order_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(order_id)
            if job is not None:
                if job.done:
                    return False
                self._stop_job(job, "cancelled")
                return True
        return self.inner.cancel_order(order_id)

    def get_order_status(self, order_id: str) -> Order:
        with self._lock:
            job = self._jobs.get(order_id)
            if job is not None:
                return job.parent
        return self.inner.get_order_status(order_id)

    def get_open_orders(self, symbol: str | None = None) -> list[Order]:
        with self._lock:
            parents = [j.parent for j in self._jobs.values()
                       if not j.done and (symbol is None or j.parent.symbol == symbol)]
            return [o for o in self.inner.get_open_orders(symbol) if not self._is_child(o)] + parents

    def get_recent_orders(self, since: datetime) -> list[Order]:
        return [o for o in self.inner.get_recent_orders(since) if not self._is_child(o)]

    def close_position(self, symbol: str, notes: str = "") -> Order | None:
        with self._lock:
            for job in self._jobs.values():
                if not job.done and job.parent.symbol == symbol:
                    self._stop_job(job, f"position close: {notes or 'exit'}")
        return self.inner.close_position(symbol, notes=notes)

    def close_all_positions(self) -> list[Order]:
        self.cancel_all("close all positions")
        return self.inner.close_all_positions()

    def cancel_all(self, reason: str = "cancel all") -> int:
        with self._lock:
            open_jobs = [j for j in self._jobs.values() if not j.done]
            for job in open_jobs:
                self._stop_job(job, reason)
            return len(open_jobs)

    # ── Job state machine ────────────────────────────────────

    def _advance(self, job: _Job, now: datetime) -> None:
        for _ in range(8):     # a few transitions per call: paper fills complete at once
            if job.done:
                return
            child = job.active
            if child is not None:
                order = self._refresh(child)
                if not order.is_complete:
                    if (child.kind == "limit" and not child.cancel_requested
                            and now - child.placed_at >= timedelta(seconds=self.config.limit_timeout_s)):
                        child.cancel_requested = True
                        self.inner.cancel_order(order.order_id)
                        order = self._refresh(child)
                    if not order.is_complete:
                        self._aggregate(job)
                        return
                self._record(job, child, now)
                job.active = None
                assert job.current is not None
                rest = job.slices[job.current] - job.slice_filled(job.current)
                if child.kind == "limit" and rest > _EPS and self.config.fallback == "market":
                    if not self._place_market(job, rest, now):
                        return
                    continue
                self._end_slice(job, now)
                continue
            if job.current is None:
                if job.next_slice >= len(job.slices):
                    self._finish(job)
                    return
                if job.next_at is not None and now < job.next_at:
                    return
                try:
                    self._place_limit(job, now)
                except OrderRejectedError as exc:
                    logger.error(f"Smart execution: slice {job.next_slice + 1} of "
                                 f"{job.parent.client_id} rejected: {exc}")
                    self._finish(job)
                    return

    def _end_slice(self, job: _Job, now: datetime) -> None:
        start = job.current_started or now
        job.next_slice = (job.current or 0) + 1
        job.current = None
        job.next_at = max(now, start + timedelta(seconds=self.config.twap_interval_s))
        self._aggregate(job)

    def _place_limit(self, job: _Job, now: datetime) -> None:
        n = job.next_slice
        quote = job.arrival if n == 0 else self.quotes.get(job.parent.symbol)
        child = Order(
            symbol=job.parent.symbol, side=job.parent.side, quantity=job.slices[n],
            order_type=OrderType.LIMIT, limit_price=marketable_limit(job.parent.side, quote, self.config),
            time_in_force="day", client_id=f"{job.parent.client_id}-s{n + 1}",
            signal_id=job.parent.signal_id, strategy_id=job.parent.strategy_id,
            notes=f"smart limit slice {n + 1}/{len(job.slices)}",
        )
        self._submit_child(job, child, "limit", n, now, quote)
        job.current, job.current_started = n, now

    def _place_market(self, job: _Job, qty: float, now: datetime) -> bool:
        n = job.current or 0
        child = Order(
            symbol=job.parent.symbol, side=job.parent.side, quantity=round(qty, 9),
            order_type=OrderType.MARKET, client_id=f"{job.parent.client_id}-s{n + 1}m",
            signal_id=job.parent.signal_id, strategy_id=job.parent.strategy_id,
            notes=f"smart market fallback slice {n + 1}/{len(job.slices)}",
        )
        try:
            self._submit_child(job, child, "market", n, now, self.quotes.get(job.parent.symbol))
        except OrderRejectedError as exc:
            logger.error(f"Smart execution: market fallback for {job.parent.client_id} rejected: {exc}")
            self._finish(job)
            return False
        return True

    def _submit_child(self, job: _Job, child: Order, kind: str, n: int,
                      now: datetime, quote: Quote) -> None:
        try:
            placed = self.inner.submit_order(child)
        except OrderRejectedError:
            raise
        except Exception as exc:
            raise OrderRejectedError(child.order_id, str(exc)) from exc
        self._child_ids.add(placed.order_id)
        c = _Child(order=placed, kind=kind, slice_no=n, placed_at=now, quote=quote)
        job.children.append(c)
        job.active = c

    def _refresh(self, child: _Child) -> Order:
        try:
            fresh = self.inner.get_order_status(child.order.order_id)
        except Exception as exc:  # noqa: BLE001 - keep the last known state
            logger.warning(f"Status check for {child.order.client_id} failed: {exc}")
            return child.order
        if fresh is not child.order:
            for name in ("status", "filled_qty", "filled_price", "filled_at", "commission"):
                value = getattr(fresh, name)
                if value is not None:
                    setattr(child.order, name, value)
        return child.order

    def _stop_job(self, job: _Job, reason: str) -> None:
        child = job.active
        if child is not None and not child.order.is_complete:
            try:
                self.inner.cancel_order(child.order.order_id)
            except Exception as exc:  # noqa: BLE001
                logger.error(f"Could not cancel {child.order.client_id}: {exc}")
            self._refresh(child)
        if child is not None:
            self._record(job, child, self._clock())
        job.active = None
        logger.warning(f"Smart execution stopped {job.parent.client_id} ({reason}); "
                       f"filled {job.parent.filled_qty:g} of {job.parent.quantity:g}")
        self._finish(job)

    def _finish(self, job: _Job) -> None:
        job.done = True
        self._aggregate(job)
        p = job.parent
        p.status = (OrderStatus.FILLED if p.filled_qty >= p.quantity - 1e-6
                    else OrderStatus.CANCELLED)

    def _aggregate(self, job: _Job) -> None:
        p = job.parent
        filled = [c.order for c in job.children
                  if (c.order.filled_qty or 0) > _EPS and c.order.filled_price]
        qty = sum(o.filled_qty for o in filled)
        p.filled_qty = qty
        p.commission = sum(c.order.commission or 0.0 for c in job.children)
        if qty > _EPS:
            vwap = sum(o.filled_qty * (o.filled_price or 0.0) for o in filled) / qty
            p.filled_price = vwap
            sign = 1.0 if p.side == OrderSide.BUY else -1.0
            p.slippage = sign * (vwap - job.arrival.mid) * qty
            p.filled_at = max((o.filled_at for o in filled if o.filled_at), default=p.filled_at)
            if not job.done:
                p.status = OrderStatus.PARTIAL if qty < p.quantity - 1e-6 else OrderStatus.FILLED

    def _record(self, job: _Job, child: _Child, now: datetime) -> None:
        if child.recorded:
            return
        child.recorded = True
        o = child.order
        qty = o.filled_qty or 0.0
        if qty <= _EPS:
            return
        if not o.filled_price:
            logger.warning(f"{o.client_id} filled {qty:g} with no price; TCA row skipped")
            return
        if self.tca is None:
            return
        side = job.parent.side
        filled_at = o.filled_at or now
        if filled_at.tzinfo is None:
            filled_at = filled_at.replace(tzinfo=UTC)
        arrived = job.arrived_at if job.arrived_at.tzinfo else job.arrived_at.replace(tzinfo=UTC)
        sign = 1.0 if side == OrderSide.BUY else -1.0
        row = TcaFill(
            book=self.tca.book, parent_client_id=job.parent.client_id or "",
            child_client_id=o.client_id or "", broker_order_id=o.order_id,
            symbol=o.symbol, side=side.value, kind=child.kind, slice_no=child.slice_no + 1,
            quantity=qty, price=o.filled_price, commission=o.commission or 0.0,
            arrival_mid=job.arrival.mid, arrival_bid=job.arrival.bid, arrival_ask=job.arrival.ask,
            quote_source=job.arrival.source, slice_mid=child.quote.mid,
            spread_bps=round(job.arrival.spread_bps, 4),
            slippage_bps=round(slippage_bps(side, o.filled_price, job.arrival.mid), 4),
            slice_slippage_bps=round(slippage_bps(side, o.filled_price, child.quote.mid), 4),
            cost_usd=round(sign * (o.filled_price - job.arrival.mid) * qty + (o.commission or 0.0), 6),
            latency_s=max(0.0, (filled_at - arrived).total_seconds()),
            created_at=now if now.tzinfo else now.replace(tzinfo=UTC),
        )
        try:
            self.tca.record(row)
        except Exception as exc:  # noqa: BLE001 - TCA must never break execution
            logger.error(f"TCA write failed for {o.client_id}: {exc}")

    def _forget_finished(self, now: datetime) -> None:
        """Keep finished parents an hour so the recorder can read their final state."""
        cutoff = now - timedelta(hours=1)
        for oid, job in list(self._jobs.items()):
            last = job.parent.filled_at or job.arrived_at
            if last.tzinfo is None:
                last = last.replace(tzinfo=UTC)
            if job.done and last < cutoff:
                del self._jobs[oid]
                for c in job.children:
                    self._child_ids.discard(c.order.order_id)

    def _is_child(self, order: Order) -> bool:
        return order.order_id in self._child_ids or is_child_client_id(order.client_id)

    def _is_halted(self) -> bool:
        if self.halted is None:
            return False
        try:
            return bool(self.halted())
        except Exception as exc:  # noqa: BLE001 - unknown state: stop, safety first
            logger.error(f"halted() check failed, stopping working orders: {exc}")
            return True

    # ── Pass-through ─────────────────────────────────────────

    def connect(self) -> None:
        self.inner.connect()

    def disconnect(self) -> None:
        self.stop(cancel=True)
        self.inner.disconnect()

    def is_connected(self) -> bool:
        return self.inner.is_connected()

    def get_account(self) -> AccountInfo:
        return self.inner.get_account()

    def get_positions(self) -> list[Position]:
        return self.inner.get_positions()

    def get_position(self, symbol: str) -> Position | None:
        return self.inner.get_position(symbol)

    def get_bars(self, symbol: str, timeframe: TimeFrame, start: datetime,
                 end: datetime | None = None, limit: int | None = None) -> pd.DataFrame:
        return self.inner.get_bars(symbol, timeframe, start, end, limit)

    def get_latest_price(self, symbol: str) -> float:
        return self.inner.get_latest_price(symbol)

    def get_asset_info(self, symbol: str) -> AssetInfo:
        return self.inner.get_asset_info(symbol)

    def get_market_hours(self, date: datetime | None = None) -> MarketHours:
        return self.inner.get_market_hours(date)

    def is_market_open(self) -> bool:
        return self.inner.is_market_open()

    def print_summary(self) -> None:
        self.inner.print_summary()

    def __getattr__(self, name: str) -> Any:
        # Broker-specific extras (PaperBroker.set_price, restore_state, fills, ...).
        if name == "inner":
            raise AttributeError(name)
        return getattr(self.inner, name)

    def __repr__(self) -> str:
        return f"SmartExecutionBroker({self.inner!r}, mode={self.config.mode})"
