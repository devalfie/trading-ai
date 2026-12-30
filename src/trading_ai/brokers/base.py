"""
trading_ai.brokers.base
=======================
Abstract broker interface (Protocol + ABC hybrid) that every concrete
broker must satisfy.  The rest of the system depends ONLY on this
interface — swapping Alpaca for Interactive Brokers requires zero
changes to the engine, risk manager, or portfolio tracker.

Concrete implementations
------------------------
  - PaperBroker   : in-process paper trading (no network calls)
  - AlpacaBroker  : Alpaca Markets REST + WebSocket
  - BinanceBroker : Binance spot/futures (stub)
  - IBBroker      : Interactive Brokers TWS (stub)
"""

from __future__ import annotations

import abc
from dataclasses import dataclass
from datetime import datetime

import pandas as pd
from loguru import logger

from trading_ai.core.ids import new_client_id
from trading_ai.core.models import (
    AssetClass,
    Order,
    OrderSide,
    OrderType,
    Position,
    TimeFrame,
)

# ══════════════════════════════════════════════════════════════
#  Account & Market-Info helpers
# ══════════════════════════════════════════════════════════════

@dataclass(frozen=True, slots=True)
class AccountInfo:
    """Snapshot of broker account state."""
    account_id:    str
    cash:          float
    equity:        float
    buying_power:  float
    currency:      str  = "USD"
    is_pattern_day_trader: bool = False
    day_trade_count: int = 0


@dataclass(frozen=True, slots=True)
class AssetInfo:
    """Metadata about a tradeable instrument."""
    symbol:       str
    name:         str
    asset_class:  AssetClass
    exchange:     str
    tradeable:    bool
    marginable:   bool
    shortable:    bool
    min_qty:      float = 1.0
    qty_increment: float = 1.0
    price_precision: int = 2


@dataclass(frozen=True, slots=True)
class MarketHours:
    """Trading session boundaries for a given date."""
    date:         datetime
    is_open:      bool
    open_time:    datetime | None
    close_time:   datetime | None
    pre_market:   datetime | None = None
    after_hours:  datetime | None = None


# ══════════════════════════════════════════════════════════════
#  Abstract Broker
# ══════════════════════════════════════════════════════════════

class AbstractBroker(abc.ABC):
    """
    Pluggable broker interface.

    All methods that touch the network or a simulated exchange raise
    BrokerError on failure — callers should wrap in try/except or use
    the tenacity retry helpers provided in each concrete class.
    """

    # ── Lifecycle ────────────────────────────────────────────

    @abc.abstractmethod
    def connect(self) -> None:
        """Establish connection to the broker (authenticate, open sockets)."""

    @abc.abstractmethod
    def disconnect(self) -> None:
        """Gracefully close all connections and release resources."""

    @abc.abstractmethod
    def is_connected(self) -> bool:
        """Return True if the broker connection is alive."""

    # ── Account ──────────────────────────────────────────────

    @abc.abstractmethod
    def get_account(self) -> AccountInfo:
        """Fetch current account cash, equity, and buying power."""

    # ── Positions ────────────────────────────────────────────

    @abc.abstractmethod
    def get_positions(self) -> list[Position]:
        """Return all currently open positions."""

    @abc.abstractmethod
    def get_position(self, symbol: str) -> Position | None:
        """
        Return the open position for a symbol, or None if there is none.

        Must raise when the broker can't be read: None means "nothing to
        close", so an error reported as None silently cancels an exit.
        """

    # ── Orders ───────────────────────────────────────────────

    @abc.abstractmethod
    def submit_order(self, order: Order) -> Order:
        """
        Submit an order to the broker.

        Returns the order with broker-assigned order_id and updated status.
        Raises OrderRejectedError if the broker refuses it.
        """

    @abc.abstractmethod
    def cancel_order(self, order_id: str) -> bool:
        """
        Request order cancellation.

        Returns True if the cancellation was accepted (the order may not
        be cancelled immediately; poll get_order_status to confirm).
        """

    @abc.abstractmethod
    def get_order_status(self, order_id: str) -> Order:
        """Return the current state of an order by its broker ID."""

    @abc.abstractmethod
    def get_open_orders(self, symbol: str | None = None) -> list[Order]:
        """Return all open/pending orders, optionally filtered by symbol."""

    def get_recent_orders(self, since: datetime) -> list[Order]:
        """
        Orders created at the broker since ``since``, including ones the engine
        didn't place (manual trades, bracket stop/target legs). Used to record
        every fill. Brokers that can't list history return [].
        """
        return []

    # ── Market Data ──────────────────────────────────────────

    @abc.abstractmethod
    def get_bars(
        self,
        symbol: str,
        timeframe: TimeFrame,
        start: datetime,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> pd.DataFrame:
        """
        Fetch historical OHLCV bars.

        Returns
        -------
        DataFrame with columns: open, high, low, close, volume
        Index: DatetimeTzAware (UTC)
        """

    @abc.abstractmethod
    def get_latest_price(self, symbol: str) -> float:
        """Return the most recent trade price for a symbol."""

    @abc.abstractmethod
    def get_asset_info(self, symbol: str) -> AssetInfo:
        """Return metadata for a tradeable instrument."""

    # ── Market Calendar ──────────────────────────────────────

    def get_market_hours(self, date: datetime | None = None) -> MarketHours:
        """Return trading session boundaries for a date (default: today)."""
        raise NotImplementedError("Market hours not implemented for this broker.")

    def is_market_open(self) -> bool:
        """Return True if the primary market is currently open for trading."""
        try:
            hours = self.get_market_hours()
            now = datetime.utcnow()
            if not hours.is_open or hours.open_time is None or hours.close_time is None:
                return False
            return hours.open_time <= now <= hours.close_time
        except NotImplementedError:
            return True  # assume open if not implemented

    # ── Helpers ──────────────────────────────────────────────

    def close_position(self, symbol: str, notes: str = "") -> Order | None:
        """
        Convenience method: submit a market order to fully close a position.
        Returns the submitted close order, or None if no position exists.
        """
        position = self.get_position(symbol)
        if position is None or position.quantity == 0:
            return None

        close_side = OrderSide.SELL if position.side == OrderSide.BUY else OrderSide.BUY
        close_order = Order(
            symbol=symbol,
            side=close_side,
            quantity=position.quantity,
            order_type=OrderType.MARKET,
            notes=notes or "position close",
            client_id=new_client_id(),
        )
        return self.submit_order(close_order)

    def close_all_positions(self) -> list[Order]:
        """Close every position at market; one failure must not leave the rest open."""
        closed: list[Order] = []
        for position in self.get_positions():
            try:
                order = self.close_position(position.symbol, notes="close_all")
            except Exception as exc:  # noqa: BLE001 - the engine checks what is left
                logger.critical(f"Could not close {position.symbol}: {exc}")
                continue
            if order is not None:
                closed.append(order)
        return closed

    def print_summary(self) -> None:
        """
        Print a brief account summary and holdings table.

        Concrete brokers can override this to provide richer output.
        """
        acct = self.get_account()
        positions = self.get_positions()
        print(f"\n{'─'*48}")
        print(f"  {type(self).__name__} Account Summary")
        print(f"{'─'*48}")
        print(f"  Cash       : ${acct.cash:>14,.2f}")
        print(f"  Equity     : ${acct.equity:>14,.2f}")
        print(f"  Positions  : {len(positions)}")
        if positions:
            for pos in positions:
                print(
                    f"    {pos.symbol:6s}  {pos.side.value.upper():4s}  "
                    f"qty={pos.quantity:.4f}  "
                    f"avg={pos.avg_entry_price:.2f}"
                )
        print(f"{'─'*48}\n")

    # ── Representation ─────────────────────────────────────────────────

    def __repr__(self) -> str:
        status = "connected" if self.is_connected() else "disconnected"
        return f"{type(self).__name__}({status})"
