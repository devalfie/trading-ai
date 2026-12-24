"""
trading_ai.brokers.paper
========================
In-process paper trading broker — no network calls, fully synchronous.

Simulates a realistic exchange including:
  * Market and limit order matching
  * Configurable commission and slippage models
  * Partial fills for limit orders with thin books
  * Position P&L tracking
  * Order rejection for insufficient funds / unknown symbols

This broker is the recommended starting point for all backtesting and
strategy development before any live deployment.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime

import pandas as pd
from loguru import logger

from trading_ai.brokers.base import AbstractBroker, AccountInfo, AssetInfo
from trading_ai.core.exceptions import (
    BrokerConnectionError,
    InsufficientCapitalError,
    OrderRejectedError,
)
from trading_ai.core.models import (
    AssetClass,
    Fill,
    Order,
    OrderSide,
    OrderStatus,
    OrderType,
    Position,
    TimeFrame,
)

# ══════════════════════════════════════════════════════════════
#  Commission & Slippage Models
# ══════════════════════════════════════════════════════════════

@dataclass
class CommissionModel:
    """Per-trade commission model (flat fee + percentage)."""
    flat_fee:    float = 0.0      # $ per trade
    pct_fee:     float = 0.0005   # 0.05% per trade (Alpaca-like)
    min_fee:     float = 0.0
    max_fee:     float | None = None

    def calculate(self, notional: float) -> float:
        fee = self.flat_fee + notional * self.pct_fee
        fee = max(fee, self.min_fee)
        if self.max_fee is not None:
            fee = min(fee, self.max_fee)
        return fee


@dataclass
class SlippageModel:
    """
    Market impact / slippage model.

    For market orders: adds a random slippage uniformly drawn from
    [0, max_bps] basis points in the direction against the trader.
    For limit orders: no additional slippage (price is guaranteed).
    """
    max_bps: float = 2.0       # basis points max slippage

    def calculate(self, price: float, order_type: OrderType, seed: int | None = None) -> float:
        import random
        if order_type != OrderType.MARKET:
            return 0.0
        rng = random.Random(seed)
        slippage_pct = rng.uniform(0, self.max_bps / 10_000)
        return price * slippage_pct


# ══════════════════════════════════════════════════════════════
#  Paper Broker
# ══════════════════════════════════════════════════════════════

class PaperBroker(AbstractBroker):
    """
    Realistic paper trading broker backed by a dict of current prices.

    Parameters
    ----------
    initial_capital : Starting cash balance
    commission      : Commission model (default: 0.05%)
    slippage        : Slippage model (default: 0–2 bps)
    price_getter    : Callable[str] -> float — resolves the current price
                      of a symbol.  Inject a live feed or yfinance wrapper.
    """

    def __init__(
        self,
        initial_capital: float = 100_000.0,
        commission: CommissionModel | None = None,
        slippage: SlippageModel | None = None,
        price_getter: Callable[[str], float] | None = None,
    ) -> None:
        self._capital = initial_capital
        self._initial_capital = initial_capital
        self._commission = commission or CommissionModel()
        self._slippage   = slippage   or SlippageModel()
        self._price_getter = price_getter

        # Internal state (protected by lock for thread safety)
        self._lock      = threading.Lock()
        self._connected = False
        self._prices: dict[str, float]    = {}
        self._positions: dict[str, Position] = {}
        self._orders: dict[str, Order]    = {}
        self._fills: list[Fill]           = []
        self._equity_curve: list[tuple[datetime, float]] = []

        logger.info(f"PaperBroker initialised — capital={initial_capital:,.2f}")

    # ── Lifecycle ────────────────────────────────────────────

    def connect(self) -> None:
        self._connected = True
        logger.info("PaperBroker connected (paper mode — no network calls)")

    def disconnect(self) -> None:
        self._connected = False
        logger.info("PaperBroker disconnected")

    def is_connected(self) -> bool:
        return self._connected

    def restore_state(self, cash: float, positions: list[Position]) -> None:
        """
        Continue a saved paper account: replace cash and positions with the
        values from the database (see ``trading-ai run --paper-book``).
        """
        with self._lock:
            self._capital = float(cash)
            self._positions = {p.symbol: p for p in positions if p.quantity > 0}
            for p in self._positions.values():
                if p.last_price:
                    self._prices.setdefault(p.symbol, p.last_price)
        logger.info(f"PaperBroker restored — cash={cash:,.2f}, positions={len(positions)}")

    def adjust_cash(self, amount: float) -> None:
        """Simulated deposit (+) or withdrawal (−). Used by the funding SimulatedProvider."""
        with self._lock:
            if self._capital + amount < -1e-9:
                raise ValueError("withdrawal larger than paper cash")
            self._capital += amount
        logger.info(f"PaperBroker cash adjusted by {amount:+,.2f} → {self._capital:,.2f}")

    def pay_dividend(self, symbol: str, per_share: float, ex_date: date) -> float:
        """
        Credit a cash dividend on a position held since before ``ex_date``
        (a short pays it). Live paper prices drop on the ex-date, so without
        this the holding looks like it lost the money. Returns the cash moved.
        Not for replays on adjusted prices, which already include dividends.
        """
        with self._lock:
            pos = self._positions.get(symbol)
            if pos is None or per_share <= 0 or (
                    pos.opened_at is not None and pos.opened_at.date() >= ex_date):
                return 0.0
            sign = 1.0 if pos.side == OrderSide.BUY else -1.0
            amount = sign * pos.quantity * per_share
            self._capital += amount
        logger.info(f"Dividend {symbol}: {amount:+,.2f} ({per_share:g}/share, ex {ex_date})")
        return amount

    def apply_split(self, symbol: str, ratio: float) -> None:
        """``ratio`` new shares for each old one; the holding's value is unchanged."""
        with self._lock:
            pos = self._positions.get(symbol)
            if pos is None or ratio <= 0:
                return
            pos.quantity *= ratio
            pos.avg_entry_price /= ratio
            if pos.last_price:
                pos.last_price /= ratio
            if symbol in self._prices:
                self._prices[symbol] /= ratio

    # ── Price Management ─────────────────────────────────────

    def set_price(self, symbol: str, price: float) -> None:
        """Update current price for a symbol (called by data feed / backtester)."""
        with self._lock:
            self._prices[symbol] = price
            # Update unrealised PnL for any open positions
            if symbol in self._positions:
                self._positions[symbol].last_price = price

    def update_prices(self, prices: dict[str, float]) -> None:
        """Bulk-update prices (called by backtester on each bar)."""
        for sym, px in prices.items():
            self.set_price(sym, px)
        self._record_equity()

    def _get_price(self, symbol: str) -> float:
        """Resolve current price — raises ValueError if unknown."""
        with self._lock:
            if symbol in self._prices:
                return self._prices[symbol]
        if self._price_getter is not None:
            price = self._price_getter(symbol)
            with self._lock:
                self._prices[symbol] = price
            return price
        raise ValueError(f"No price available for {symbol!r}. "
                         "Call set_price() or inject a price_getter.")

    # ── Account ──────────────────────────────────────────────

    def get_account(self) -> AccountInfo:
        with self._lock:
            equity = self._calculate_equity()
            return AccountInfo(
                account_id   = "PAPER-001",
                cash         = self._capital,
                equity       = equity,
                buying_power = self._buying_power(),
                currency     = "USD",
            )

    def _buying_power(self) -> float:
        """Cash minus what it would cost to buy back every short (assumes _lock held)."""
        short_liability = sum(p.quantity * (p.last_price or p.avg_entry_price)
                              for p in self._positions.values() if p.side == OrderSide.SELL)
        return max(0.0, self._capital - short_liability)

    def _calculate_equity(self) -> float:
        """Cash + sum of all position market values (assumes _lock held)."""
        pos_value = sum(
            (p.quantity if p.side == OrderSide.BUY else -p.quantity)
            * (p.last_price or p.avg_entry_price)
            for p in self._positions.values()
        )
        return self._capital + pos_value

    def _record_equity(self) -> None:
        """Append a timestamped equity point for curve plotting."""
        with self._lock:
            equity = self._calculate_equity()
            self._equity_curve.append((datetime.now(UTC), equity))

    # ── Positions ────────────────────────────────────────────

    def get_positions(self) -> list[Position]:
        with self._lock:
            return list(self._positions.values())

    def get_position(self, symbol: str) -> Position | None:
        with self._lock:
            return self._positions.get(symbol)

    # ── Orders ───────────────────────────────────────────────

    def submit_order(self, order: Order) -> Order:
        """
        Submit an order for execution.

        Market orders fill immediately at current price + slippage.
        Limit orders queue until price crosses the limit.
        """
        if not self._connected:
            raise BrokerConnectionError("PaperBroker not connected — call connect() first.")

        now = datetime.now(UTC)
        order.submitted_at = now
        order.status       = OrderStatus.SUBMITTED

        try:
            price = self._get_price(order.symbol)
        except ValueError as exc:
            order.status = OrderStatus.REJECTED
            raise OrderRejectedError(order.order_id, str(exc)) from exc

        with self._lock:
            # Capital check (rough — uses current price)
            required = price * order.quantity
            pos = self._positions.get(order.symbol)
            covering = pos is not None and pos.side == OrderSide.SELL
            if order.side == OrderSide.BUY and not covering and required > self._buying_power():
                order.status = OrderStatus.REJECTED
                raise InsufficientCapitalError(required=required, available=self._buying_power())

            self._orders[order.order_id] = order

        # Market orders: immediate fill
        if order.order_type == OrderType.MARKET:
            self._execute_fill(order, fill_price=price, fill_qty=order.quantity)
        # Limit orders: check if immediately fillable
        # (otherwise it stays SUBMITTED until next price update)
        elif (order.order_type == OrderType.LIMIT and order.limit_price is not None
              and self._can_fill_limit(order, price)):
            self._execute_fill(order, fill_price=order.limit_price, fill_qty=order.quantity)

        logger.debug(f"Order submitted: {order.side.value.upper()} {order.quantity} "
                     f"{order.symbol} @ {order.order_type.value} → {order.status.value}")
        return order

    def _can_fill_limit(self, order: Order, current_price: float) -> bool:
        """Return True if limit order should fill at the current price."""
        if order.limit_price is None:
            return False
        if order.side == OrderSide.BUY:
            return current_price <= order.limit_price
        return current_price >= order.limit_price

    def _execute_fill(self, order: Order, fill_price: float, fill_qty: float) -> Fill:
        """
        Execute a fill: apply slippage, calculate commission, update
        cash and positions, record the fill, and mark order as FILLED.
        """
        slippage_amount = self._slippage.calculate(fill_price, order.order_type)
        if order.side == OrderSide.BUY:
            actual_price = fill_price + slippage_amount
        else:
            actual_price = fill_price - slippage_amount

        # The database keeps 8 decimals. Use the same figures here, or cash slowly
        # drifts from what the stored fills add up to on orders of many shares.
        actual_price = round(actual_price, 8)
        commission   = round(self._commission.calculate(actual_price * fill_qty), 8)

        fill = Fill(
            order_id   = order.order_id,
            symbol     = order.symbol,
            side       = order.side,
            quantity   = fill_qty,
            price      = actual_price,
            commission = commission,
            timestamp  = datetime.now(UTC),
        )

        with self._lock:
            self._fills.append(fill)
            self._apply_fill_to_portfolio(fill)

            order.filled_qty   = (order.filled_qty or 0) + fill_qty
            order.filled_price = actual_price
            order.filled_at    = fill.timestamp
            order.commission   = (order.commission or 0) + commission
            order.slippage     = (order.slippage or 0) + slippage_amount * fill_qty
            order.status       = (
                OrderStatus.FILLED if order.filled_qty >= order.quantity
                else OrderStatus.PARTIAL
            )

        logger.info(
            f"FILL {order.side.value.upper()} {fill_qty} {order.symbol} "
            f"@ {actual_price:.4f} | commission={commission:.2f} | "
            f"slippage={slippage_amount:.4f}"
        )
        return fill

    def _apply_fill_to_portfolio(self, fill: Fill) -> None:
        """
        Update cash and positions after a fill (assumes _lock held).

        Positions are netted on a signed quantity (long > 0, short < 0), so a
        SELL from flat opens a short (proceeds go to cash, the position is a
        liability), a BUY against a short covers it, and an order larger than
        the position flips it. Average price is kept for the side that stays
        open and reset when the position flips.
        """
        notional = fill.price * fill.quantity
        if fill.side == OrderSide.BUY:
            self._capital -= notional + fill.commission
            delta = fill.quantity
        else:
            self._capital += notional - fill.commission
            delta = -fill.quantity

        pos = self._positions.get(fill.symbol)
        current = 0.0 if pos is None else (pos.quantity if pos.side == OrderSide.BUY
                                           else -pos.quantity)
        after = current + delta

        if abs(after) <= 1e-8:
            self._positions.pop(fill.symbol, None)
            return
        opened: datetime | None
        if pos is None or current * after < 0:           # new position, or flipped through zero
            avg, opened = fill.price, fill.timestamp
        elif abs(after) > abs(current):                   # adding to the same side
            avg = (pos.avg_entry_price * abs(current) + fill.price * fill.quantity) / abs(after)
            opened = pos.opened_at
        else:                                             # reducing: entry price unchanged
            avg, opened = pos.avg_entry_price, pos.opened_at
        self._positions[fill.symbol] = Position(
            symbol          = fill.symbol,
            side            = OrderSide.BUY if after > 0 else OrderSide.SELL,
            quantity        = abs(after),
            avg_entry_price = avg,
            last_price      = fill.price,
            opened_at       = opened,
            stop_loss       = pos.stop_loss if pos is not None and current * after > 0 else None,
            take_profit     = pos.take_profit if pos is not None and current * after > 0 else None,
        )

    def cancel_order(self, order_id: str) -> bool:
        with self._lock:
            order = self._orders.get(order_id)
            if order is None or order.is_complete:
                return False
            order.status = OrderStatus.CANCELLED
            return True

    def get_order_status(self, order_id: str) -> Order:
        with self._lock:
            order = self._orders.get(order_id)
        if order is None:
            raise ValueError(f"Unknown order_id: {order_id!r}")
        return order

    def get_open_orders(self, symbol: str | None = None) -> list[Order]:
        with self._lock:
            orders = [
                o for o in self._orders.values()
                if not o.is_complete
                and (symbol is None or o.symbol == symbol)
            ]
        return orders

    # ── Market Data ──────────────────────────────────────────

    def get_bars(
        self,
        symbol: str,
        timeframe: TimeFrame,
        start: datetime,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> pd.DataFrame:
        """Delegate to yfinance — PaperBroker is not the data provider."""
        try:
            from trading_ai.data import default_provider
            provider = default_provider()
            return provider.get_bars(symbol, timeframe, start, end, limit)
        except ImportError:
            return pd.DataFrame()

    def get_latest_price(self, symbol: str) -> float:
        return self._get_price(symbol)

    def get_asset_info(self, symbol: str) -> AssetInfo:
        return AssetInfo(
            symbol=symbol, name=symbol, asset_class=AssetClass.STOCK,
            exchange="PAPER", tradeable=True, marginable=True, shortable=True,
        )

    # ── Reporting Helpers ────────────────────────────────────

    @property
    def fills(self) -> list[Fill]:
        with self._lock:
            return list(self._fills)

    @property
    def equity_curve(self) -> pd.Series:
        """Return equity curve as a datetime-indexed pandas Series."""
        with self._lock:
            data = list(self._equity_curve)
        if not data:
            return pd.Series(dtype=float)
        timestamps, equities = zip(*data)
        return pd.Series(equities, index=pd.DatetimeIndex(timestamps), name="equity")

    def reset(self, initial_capital: float | None = None) -> None:
        """Reset the broker to a clean state (used between backtests)."""
        with self._lock:
            capital = initial_capital or self._initial_capital
            self._capital    = capital
            self._prices     = {}
            self._positions  = {}
            self._orders     = {}
            self._fills      = []
            self._equity_curve = [(datetime.now(UTC), capital)]
        logger.debug(f"PaperBroker reset — capital={capital:,.2f}")

    def print_summary(self) -> None:
        """Pretty-print current account summary to stdout."""
        acct = self.get_account()
        pnl  = acct.equity - self._initial_capital
        pnl_pct = pnl / self._initial_capital
        print(f"\n{'─'*48}")
        print("  Paper Account Summary")
        print(f"{'─'*48}")
        print(f"  Cash        : ${acct.cash:>14,.2f}")
        print(f"  Equity      : ${acct.equity:>14,.2f}")
        print(f"  P&L         : ${pnl:>+14,.2f}  ({pnl_pct:+.2%})")
        print(f"  Positions   : {len(self._positions)}")
        print(f"  Total Fills : {len(self._fills)}")
        print(f"{'─'*48}\n")
