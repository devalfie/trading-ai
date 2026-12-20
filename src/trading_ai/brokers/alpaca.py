"""
trading_ai.brokers.alpaca
=========================
Alpaca Markets broker — paper and live trading via the Alpaca REST API.

Install extras:  pip install "trading-ai[alpaca]"

Supports:
  - US equities and ETFs
  - Crypto (via Alpaca Crypto API)
  - Paper and live accounts
  - Fractional shares
  - Extended hours trading

Environment variables required:
  ALPACA_API_KEY    : API key ID
  ALPACA_SECRET_KEY : Secret key
  ALPACA_BASE_URL   : https://paper-api.alpaca.markets (paper)
                    : https://api.alpaca.markets        (live)
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

import pandas as pd
from loguru import logger
from tenacity import retry, stop_after_attempt, wait_exponential

from trading_ai.brokers.base import AbstractBroker, AccountInfo, AssetInfo, MarketHours
from trading_ai.core.exceptions import (
    AuthenticationError, BrokerConnectionError, OrderRejectedError,
)
from trading_ai.core.models import (
    AssetClass, Fill, Order, OrderSide, OrderStatus, OrderType,
    Position, TimeFrame,
)


def _as_dt(value: Any) -> datetime | None:
    """Alpaca returns timestamps as datetime/pandas Timestamp or ISO strings."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _import_alpaca() -> Any:
    """Lazy import with friendly error message."""
    try:
        import alpaca_trade_api as tradeapi  # type: ignore[import]
        return tradeapi
    except ImportError as exc:
        raise ImportError(
            "Alpaca broker requires 'alpaca-trade-api'. "
            "Install with: pip install 'trading-ai[alpaca]'"
        ) from exc


class AlpacaBroker(AbstractBroker):
    """
    Alpaca Markets broker implementation.

    Usage
    -----
    broker = AlpacaBroker(
        api_key    = "...",
        secret_key = "...",
        base_url   = "https://paper-api.alpaca.markets",
    )
    broker.connect()
    account = broker.get_account()
    """

    # Map Alpaca timeframe strings → our TimeFrame enum
    _TF_MAP: dict[TimeFrame, str] = {
        TimeFrame.M1:  "1Min",
        TimeFrame.M5:  "5Min",
        TimeFrame.M15: "15Min",
        TimeFrame.M30: "30Min",
        TimeFrame.H1:  "1Hour",
        TimeFrame.H4:  "4Hour",
        TimeFrame.D1:  "1Day",
        TimeFrame.W1:  "1Week",
    }

    def __init__(
        self,
        api_key:    str | None = None,
        secret_key: str | None = None,
        base_url:   str | None = None,
        bracket_orders: bool | None = None,
    ) -> None:
        self._api_key    = api_key    or os.environ.get("ALPACA_API_KEY", "")
        self._secret_key = secret_key or os.environ.get("ALPACA_SECRET_KEY", "")
        url = base_url or os.environ.get("ALPACA_BASE_URL", "https://paper-api.alpaca.markets")
        normalized = url.rstrip("/")
        if normalized.endswith("/v2"):
            normalized = normalized[: -3]
        self._base_url = normalized
        self._api: Any = None
        self._connected = False
        # Opt-in: send entries as bracket orders so Alpaca itself holds the
        # stop-loss and take-profit (survives engine downtime and gaps between
        # cycles). Whole-share entries only (Alpaca rule).
        if bracket_orders is None:
            bracket_orders = os.environ.get("TRADING_ALPACA_BRACKET_ORDERS", "").strip().lower() \
                in ("1", "true", "yes")
        self._bracket = bracket_orders

        if not self._api_key or not self._secret_key:
            raise AuthenticationError(
                "Alpaca credentials missing. Set ALPACA_API_KEY and ALPACA_SECRET_KEY."
            )

    # ── Lifecycle ────────────────────────────────────────────

    def connect(self) -> None:
        tradeapi = _import_alpaca()
        try:
            self._api = tradeapi.REST(
                key_id=self._api_key,
                secret_key=self._secret_key,
                base_url=self._base_url,
            )
            # Validate credentials
            self._api.get_account()
            self._connected = True
            mode = "PAPER" if "paper" in self._base_url else "LIVE"
            logger.info(f"AlpacaBroker connected [{mode}] → {self._base_url}")
        except Exception as exc:
            raise BrokerConnectionError(f"Alpaca connection failed: {exc}") from exc

    def disconnect(self) -> None:
        self._api = None
        self._connected = False
        logger.info("AlpacaBroker disconnected")

    def is_connected(self) -> bool:
        return self._connected and self._api is not None

    def _require_connection(self) -> None:
        if not self.is_connected():
            raise BrokerConnectionError("AlpacaBroker not connected. Call connect() first.")

    # ── Account ──────────────────────────────────────────────

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    def get_account(self) -> AccountInfo:
        self._require_connection()
        acct = self._api.get_account()
        return AccountInfo(
            account_id   = acct.id,
            cash         = float(acct.cash),
            equity       = float(acct.equity),
            buying_power = float(acct.buying_power),
            currency     = "USD",
            is_pattern_day_trader = acct.pattern_day_trader,
            day_trade_count = int(acct.daytrade_count),
        )

    # ── Positions ────────────────────────────────────────────

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    def get_positions(self) -> list[Position]:
        self._require_connection()
        raw_positions = self._api.list_positions()
        return [self._convert_position(p) for p in raw_positions]

    def get_position(self, symbol: str) -> Position | None:
        self._require_connection()
        try:
            raw = self._api.get_position(symbol)
            return self._convert_position(raw)
        except Exception:
            return None

    def _convert_position(self, raw: Any) -> Position:
        side = OrderSide.BUY if float(raw.qty) > 0 else OrderSide.SELL
        return Position(
            symbol          = raw.symbol,
            side            = side,
            quantity        = abs(float(raw.qty)),
            avg_entry_price = float(raw.avg_entry_price),
            last_price      = float(raw.current_price),
        )

    # ── Orders ───────────────────────────────────────────────

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    def submit_order(self, order: Order) -> Order:
        self._require_connection()
        kwargs: dict[str, Any] = {
            "symbol":       order.symbol,
            "qty":          str(order.quantity),
            "side":         order.side.value,
            "type":         order.order_type.value.replace("_", " "),
            "time_in_force": order.time_in_force,
        }
        if order.limit_price:
            kwargs["limit_price"] = str(order.limit_price)
        if order.stop_price:
            kwargs["stop_price"] = str(order.stop_price)
        # Idempotency key: Alpaca refuses a second order with the same
        # client_order_id, and lets us look the order up by it if the
        # response to our submit was lost.
        if order.client_id:
            kwargs["client_order_id"] = order.client_id
        if self._use_bracket(order):
            kwargs["order_class"] = "bracket"
            kwargs["time_in_force"] = "gtc"   # legs must outlive the trading day
            kwargs["take_profit"] = {"limit_price": f"{order.take_profit:.2f}"}
            kwargs["stop_loss"] = {"stop_price": f"{order.stop_loss:.2f}"}

        try:
            # If this is a new short order, verify the asset supports shorting/margin.
            if order.side == OrderSide.SELL:
                current_pos = self.get_position(order.symbol)
                if current_pos is None or current_pos.side == OrderSide.SELL:
                    if order.quantity < 1:
                        raise OrderRejectedError(
                            order.order_id,
                            "Fractional short orders cannot be placed on Alpaca.",
                        )
                    if not float(order.quantity).is_integer():
                        original_qty = order.quantity
                        order.quantity = float(int(order.quantity))
                        kwargs["qty"] = str(order.quantity)
                        logger.warning(
                            f"Adjusted fractional short quantity from {original_qty:.4f} "
                            f"to {order.quantity:.0f} for Alpaca short order."
                        )
                    asset_info = self.get_asset_info(order.symbol)
                    if not asset_info.marginable or not asset_info.shortable:
                        raise OrderRejectedError(
                            order.order_id,
                            f"Short order blocked: marginable={asset_info.marginable}, "
                            f"shortable={asset_info.shortable}",
                        )

            raw = self._api.submit_order(**kwargs)
            order.broker_exits = kwargs.get("order_class") == "bracket"
            order.order_id    = raw.id
            order.status      = OrderStatus.SUBMITTED
            order.submitted_at = datetime.now(timezone.utc)
            return order
        except OrderRejectedError:
            order.status = OrderStatus.REJECTED
            raise
        except Exception as exc:
            adopted = self._find_by_client_id(order)
            if adopted is not None:
                logger.warning(
                    f"Alpaca submit for {order.symbol} errored ({type(exc).__name__}) but the "
                    f"order exists (client id {order.client_id}); adopting it, not resubmitting."
                )
                return adopted
            order.status = OrderStatus.REJECTED
            logger.error(
                f"Alpaca submit_order failed for {order.symbol} {order.side.value}: {type(exc).__name__}: {exc}"
            )
            raise OrderRejectedError(order.order_id, str(exc)) from exc

    def _use_bracket(self, order: Order) -> bool:
        return (self._bracket and order.order_type == OrderType.MARKET
                and order.stop_loss is not None and order.take_profit is not None
                and float(order.quantity).is_integer() and order.quantity >= 1)

    def close_position(self, symbol: str, notes: str = "") -> Order | None:
        """Cancel the symbol's open orders (e.g. bracket legs holding the shares) first."""
        try:
            for o in self.get_open_orders(symbol):
                self.cancel_order(o.order_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Could not cancel open orders for {symbol} before closing: {exc}")
        return super().close_position(symbol, notes=notes)

    def get_recent_orders(self, since: datetime) -> list[Order]:
        self._require_connection()
        raws = self._api.list_orders(status="all", after=since.isoformat(), nested=True,
                                     limit=500, direction="asc")
        out: list[Order] = []
        for raw in raws:
            out.append(self._convert_order(raw))
            out.extend(self._convert_order(leg) for leg in (getattr(raw, "legs", None) or []))
        return out

    def _find_by_client_id(self, order: Order) -> Order | None:
        """After an ambiguous submit error, check whether the order reached Alpaca."""
        if not order.client_id:
            return None
        try:
            raw = self._api.get_order_by_client_order_id(order.client_id)
        except Exception:
            return None
        found = self._convert_order(raw)
        order.order_id = found.order_id
        order.status = found.status
        order.filled_qty = found.filled_qty
        order.filled_price = found.filled_price
        order.submitted_at = found.submitted_at or datetime.now(timezone.utc)
        return order

    def cancel_order(self, order_id: str) -> bool:
        self._require_connection()
        try:
            self._api.cancel_order(order_id)
            return True
        except Exception:
            return False

    def get_order_status(self, order_id: str) -> Order:
        self._require_connection()
        raw = self._api.get_order(order_id)
        return self._convert_order(raw)

    def get_open_orders(self, symbol: str | None = None) -> list[Order]:
        self._require_connection()
        raw_orders = self._api.list_orders(status="open")
        orders = [self._convert_order(o) for o in raw_orders]
        if symbol:
            orders = [o for o in orders if o.symbol == symbol]
        return orders

    def _convert_order(self, raw: Any) -> Order:
        status_map = {
            "new": OrderStatus.SUBMITTED,
            "accepted": OrderStatus.SUBMITTED,
            "pending_new": OrderStatus.SUBMITTED,
            "partially_filled": OrderStatus.PARTIAL,
            "filled": OrderStatus.FILLED,
            "canceled": OrderStatus.CANCELLED,
            "rejected": OrderStatus.REJECTED,
            "expired": OrderStatus.EXPIRED,
        }
        return Order(
            symbol       = raw.symbol,
            side         = OrderSide(raw.side),
            quantity     = float(raw.qty),
            order_type   = OrderType.MARKET,
            status       = status_map.get(raw.status, OrderStatus.PENDING),
            order_id     = raw.id,
            filled_qty   = float(raw.filled_qty or 0),
            filled_price = float(raw.filled_avg_price or 0) or None,
            client_id    = getattr(raw, "client_order_id", None),
            submitted_at = _as_dt(getattr(raw, "submitted_at", None)),
            filled_at    = _as_dt(getattr(raw, "filled_at", None)),
        )

    # ── Market Data ──────────────────────────────────────────

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    def get_bars(
        self,
        symbol: str,
        timeframe: TimeFrame,
        start: datetime,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> pd.DataFrame:
        self._require_connection()
        tf_str = self._TF_MAP.get(timeframe, "1Day")
        end = end or datetime.now(timezone.utc)

        bars = self._api.get_bars(
            symbol,
            tf_str,
            start=start.isoformat(),
            end=end.isoformat(),
            limit=limit or 1000,
            adjustment="all",
        ).df

        bars.index = pd.to_datetime(bars.index, utc=True)
        bars.rename(columns={"o": "open", "h": "high", "l": "low",
                              "c": "close", "v": "volume"}, inplace=True)
        return bars[["open", "high", "low", "close", "volume"]]

    def get_latest_price(self, symbol: str) -> float:
        self._require_connection()
        trade = self._api.get_latest_trade(symbol)
        return float(trade.price)

    def get_asset_info(self, symbol: str) -> AssetInfo:
        self._require_connection()
        asset = self._api.get_asset(symbol)
        asset_class_name = (
            getattr(asset, "asset_class", None)
            or getattr(asset, "class_", None)
            or getattr(asset, "class", None)
            or "stock"
        )
        return AssetInfo(
            symbol      = asset.symbol,
            name        = asset.name,
            asset_class = AssetClass.CRYPTO if asset_class_name == "crypto" else AssetClass.STOCK,
            exchange    = asset.exchange,
            tradeable   = asset.tradable,
            marginable  = asset.marginable,
            shortable   = asset.shortable,
        )
