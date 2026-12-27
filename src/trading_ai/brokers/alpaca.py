"""
trading_ai.brokers.alpaca
=========================
Alpaca Markets broker: paper and live trading through Alpaca's official
``alpaca-py`` SDK (``TradingClient`` for orders/account, ``StockHistoricalDataClient``
for market data).

Install extras:  pip install "trading-ai[alpaca]"

Supports:
  - US equities and ETFs
  - Paper and live accounts
  - Fractional shares (long side; Alpaca refuses fractional shorts)
  - Idempotent submits via ``client_order_id``
  - Opt-in bracket orders (TRADING_ALPACA_BRACKET_ORDERS=1)

Environment variables:
  ALPACA_API_KEY    : API key ID
  ALPACA_SECRET_KEY : Secret key
  ALPACA_BASE_URL   : https://paper-api.alpaca.markets (paper, default)
                    : https://api.alpaca.markets        (live)
  ALPACA_DATA_FEED  : market-data feed, "iex" (free plan, default) or "sip" (paid)
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pandas as pd
from loguru import logger
from tenacity import retry, retry_if_not_exception_type, stop_after_attempt, wait_exponential

from trading_ai.brokers.base import AbstractBroker, AccountInfo, AssetInfo
from trading_ai.core.exceptions import (
    AuthenticationError,
    BrokerConnectionError,
    OrderOutcomeUnknownError,
    OrderRejectedError,
)
from trading_ai.core.ids import new_client_id
from trading_ai.core.models import (
    AssetClass,
    Order,
    OrderSide,
    OrderStatus,
    OrderType,
    Position,
    TimeFrame,
)

PAPER_URL = "https://paper-api.alpaca.markets"
LIVE_URL = "https://api.alpaca.markets"

# Alpaca order status → ours. Anything not listed maps to PENDING.
_STATUS_MAP: dict[str, OrderStatus] = {
    "new": OrderStatus.SUBMITTED,
    "accepted": OrderStatus.SUBMITTED,
    "pending_new": OrderStatus.SUBMITTED,
    "accepted_for_bidding": OrderStatus.SUBMITTED,
    "held": OrderStatus.SUBMITTED,            # bracket leg waiting for its parent
    "pending_cancel": OrderStatus.SUBMITTED,
    "pending_replace": OrderStatus.SUBMITTED,
    "partially_filled": OrderStatus.PARTIAL,
    "filled": OrderStatus.FILLED,
    "canceled": OrderStatus.CANCELLED,
    "replaced": OrderStatus.CANCELLED,
    "done_for_day": OrderStatus.EXPIRED,
    "rejected": OrderStatus.REJECTED,
    "suspended": OrderStatus.REJECTED,
    "expired": OrderStatus.EXPIRED,
}

# How long an order Alpaca says it doesn't have may still be on its way.
UNKNOWN_GRACE_SECONDS = 120.0

# Client ids of the engine's own day stops, so they can be told from other orders.
STOP_PREFIX = "stop-"
# Alpaca cancels a good-till-cancelled order 90 days after it was placed.
# Replacing it at 60 leaves at least 30 days of cover if the computer then stops.
STOP_RENEW_AFTER = timedelta(days=60)
_DONE = (OrderStatus.CANCELLED, OrderStatus.FILLED, OrderStatus.EXPIRED, OrderStatus.REJECTED)

_TYPE_MAP: dict[str, OrderType] = {t.value: t for t in OrderType}


def _val(x: Any) -> Any:
    """alpaca-py returns str-enums; plain strings come back from fakes and raw data."""
    return getattr(x, "value", x)


def _due_for_renewal(order: Order) -> bool:
    placed = order.submitted_at
    return placed is not None and datetime.now(UTC) - placed >= STOP_RENEW_AFTER


def _as_dt(value: Any) -> datetime | None:
    """Timestamps arrive as datetime (alpaca-py) or ISO strings (raw data)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _status_code(exc: BaseException) -> int | None:
    try:
        code = getattr(exc, "status_code", None)
    except Exception:  # the SDK derives it from a response that may be missing
        return None
    return code if isinstance(code, int) else None


def _is_refusal(exc: BaseException) -> bool:
    """True only when Alpaca answered and said no, so no order exists."""
    code = _status_code(exc)
    return (code is not None and 400 <= code < 500 and code != 408
            and "client_order_id must be unique" not in str(exc))


def _import_alpaca() -> Any:
    """Lazy import of the SDK with a friendly error message."""
    try:
        import alpaca.trading.client as trading_client
    except ImportError as exc:
        raise ImportError(
            "Alpaca broker requires the official 'alpaca-py' SDK. "
            "Install with: pip install 'trading-ai[alpaca]'"
        ) from exc
    return trading_client


class AlpacaBroker(AbstractBroker):
    """
    Alpaca Markets broker implementation (alpaca-py).

    Usage
    -----
    broker = AlpacaBroker(api_key="...", secret_key="...", base_url=PAPER_URL)
    broker.connect()
    account = broker.get_account()
    """

    def __init__(
        self,
        api_key:    str | None = None,
        secret_key: str | None = None,
        base_url:   str | None = None,
        bracket_orders: bool | None = None,
        data_feed: str | None = None,
        day_stops: bool | None = None,
        lasting_stops: bool | None = None,
        allow_short: bool = False,
    ) -> None:
        self._api_key    = api_key    or os.environ.get("ALPACA_API_KEY", "")
        self._secret_key = secret_key or os.environ.get("ALPACA_SECRET_KEY", "")
        url = base_url or os.environ.get("ALPACA_BASE_URL", PAPER_URL)
        normalized = url.rstrip("/")
        if normalized.endswith("/v2"):
            normalized = normalized[: -3]
        self._base_url = normalized
        self._paper = "paper" in normalized
        # Unset means IEX: left to Alpaca it is SIP, which a free account is refused.
        self._data_feed = ((data_feed or os.environ.get("ALPACA_DATA_FEED", "")).strip().lower()
                           or "iex")
        self._api: Any = None        # alpaca.trading.client.TradingClient
        self._data: Any = None       # alpaca.data.historical.StockHistoricalDataClient
        self._connected = False
        # Real money: every order that opens or adds to a position needs this to pass.
        self._live_proof: Callable[[], Any] | None = None
        # Submits whose outcome is unknown: client id -> (order, monotonic time).
        self._unsettled: dict[str, tuple[Order, float]] = {}
        self._unsettled_lock = threading.Lock()
        self._settled: list[tuple[Order, bool]] = []   # not yet collected by the engine
        # One order operation at a time. Without it, the run loop could put a
        # stop back between the kill switch's cancel and its sell.
        self._order_lock = threading.RLock()
        self._monotonic = time.monotonic
        # Opt-in: send entries as bracket orders so Alpaca itself holds the
        # stop-loss and take-profit (survives engine downtime and gaps between
        # cycles). Whole-share entries only (Alpaca rule).
        if bracket_orders is None:
            bracket_orders = os.environ.get("TRADING_ALPACA_BRACKET_ORDERS", "").strip().lower() \
                in ("1", "true", "yes")
        self._bracket = bracket_orders
        # A day stop resting at Alpaca for each position with a stop level, so
        # it is still sold if this computer sleeps or crashes that day.
        if day_stops is None:
            day_stops = os.environ.get("TRADING_ALPACA_DAY_STOPS", "1").strip().lower() \
                not in ("0", "false", "no")
        self._day_stops = day_stops
        # Off until checked on a real paper account (scripts/check_alpaca_paper.py).
        if lasting_stops is None:
            lasting_stops = os.environ.get("TRADING_ALPACA_LASTING_STOPS", "0").strip().lower() \
                in ("1", "true", "yes")
        self._lasting_stops = lasting_stops
        self._sleep = time.sleep
        # Off: a sell is only sent for shares Alpaca says are held right now.
        self._allow_short = allow_short

        if not self._api_key or not self._secret_key:
            raise AuthenticationError(
                "Alpaca credentials missing. Set ALPACA_API_KEY and ALPACA_SECRET_KEY."
            )

    # ── Real-money lock ──────────────────────────────────────

    def require_live_proof(self, proof: Callable[[], Any]) -> None:
        """``proof()`` returns a ``governance.proof.Verdict``; see that module."""
        self._live_proof = proof

    def _check_real_money(self, order: Order) -> None:
        """On anything but Alpaca's paper server, only let a position shrink unless
        the proof passes. With no proof attached, nothing can be opened."""
        if self._base_url == PAPER_URL or self._only_reduces(order):
            return
        reason = "no proof has been checked"
        if self._live_proof is not None:
            try:
                verdict = self._live_proof()
                if verdict.passed is True:
                    return
                reason = " ".join(verdict.reasons)
            except Exception as exc:  # noqa: BLE001 - an unknown answer is a no
                reason = f"the proof could not be checked ({type(exc).__name__})"
        order.status = OrderStatus.REJECTED
        logger.error(f"Real money is locked: {order.symbol} {order.side.value} not sent. {reason}")
        raise OrderRejectedError(order.order_id, f"Real money is locked: {reason}")

    def _only_reduces(self, order: Order) -> bool:
        """Whether the order shrinks a position that is really held. If Alpaca can't
        say, the answer is no: a blind sell could open a short on a margin account."""
        try:
            try:
                raw = self._api.get_open_position(order.symbol)
            except Exception as exc:  # noqa: BLE001
                if _status_code(exc) == 404 or "does not exist" in str(exc):
                    return False
                # One lookup failed: ask for the whole list before refusing an exit.
                raw = next((p for p in self._api.get_all_positions()
                            if p.symbol == order.symbol), None)
            if raw is None:
                return False
            held = self._convert_position(raw)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"Cannot read the {order.symbol} position: {exc}")
            return False
        return order.side != held.side and order.quantity <= held.quantity + 1e-9

    # ── Lifecycle ────────────────────────────────────────────

    def connect(self) -> None:
        trading_client = _import_alpaca()
        from alpaca.data.historical import StockHistoricalDataClient

        # Only override the SDK's own URLs for a non-standard endpoint (proxy/testing).
        override = None if self._base_url in (PAPER_URL, LIVE_URL) else self._base_url
        try:
            self._api = trading_client.TradingClient(
                api_key=self._api_key, secret_key=self._secret_key,
                paper=self._paper, url_override=override,
            )
            self._data = StockHistoricalDataClient(
                api_key=self._api_key, secret_key=self._secret_key,
            )
            self._api.get_account()          # validate credentials
            self._connected = True
            mode = "PAPER" if self._paper else "LIVE"
            logger.info(f"AlpacaBroker connected [{mode}] → {self._base_url}")
        except Exception as exc:
            self._api = self._data = None
            raise BrokerConnectionError(f"Alpaca connection failed: {exc}") from exc

    def disconnect(self) -> None:
        self._api = None
        self._data = None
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
            account_id   = str(acct.id),
            cash         = float(acct.cash or 0),
            equity       = float(acct.equity or 0),
            buying_power = float(acct.buying_power or 0),
            currency     = str(_val(getattr(acct, "currency", None)) or "USD"),
            # Alpaca removed these two on 2026-07-06 (FINRA Notice 26-10).
            is_pattern_day_trader = bool(getattr(acct, "pattern_day_trader", None)),
            day_trade_count = int(getattr(acct, "daytrade_count", None) or 0),
        )

    # ── Positions ────────────────────────────────────────────

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    def get_positions(self) -> list[Position]:
        self._require_connection()
        return [self._convert_position(p) for p in self._api.get_all_positions()]

    def get_position(self, symbol: str) -> Position | None:
        self._require_connection()
        try:
            raw = self._api.get_open_position(symbol)
        except Exception:
            return None                      # 404: no position
        return self._convert_position(raw)

    def _convert_position(self, raw: Any) -> Position:
        qty = float(raw.qty)
        side_raw = _val(getattr(raw, "side", None))
        if side_raw in ("long", "short"):
            side = OrderSide.BUY if side_raw == "long" else OrderSide.SELL
        else:
            side = OrderSide.BUY if qty > 0 else OrderSide.SELL
        current = getattr(raw, "current_price", None)
        return Position(
            symbol          = raw.symbol,
            side            = side,
            quantity        = abs(qty),
            avg_entry_price = float(raw.avg_entry_price),
            last_price      = float(current) if current is not None else 0.0,
        )

    # ── Orders ───────────────────────────────────────────────

    def _build_request(self, order: Order, bracket: bool) -> Any:
        """Turn our Order into an alpaca-py order request."""
        from alpaca.trading import enums, requests

        common: dict[str, Any] = {
            "symbol": order.symbol,
            "qty": order.quantity,
            "side": enums.OrderSide(order.side.value),
            "time_in_force": enums.TimeInForce("gtc" if bracket else order.time_in_force),
        }
        # Idempotency key: Alpaca refuses a second order with the same
        # client_order_id, and lets us look the order up by it if the
        # response to our submit was lost.
        if order.client_id:
            common["client_order_id"] = order.client_id
        if bracket:
            common["order_class"] = enums.OrderClass.BRACKET
            common["take_profit"] = requests.TakeProfitRequest(
                limit_price=round(float(order.take_profit or 0), 2))
            common["stop_loss"] = requests.StopLossRequest(
                stop_price=round(float(order.stop_loss or 0), 2))

        otype = order.order_type
        if otype == OrderType.LIMIT:
            return requests.LimitOrderRequest(limit_price=order.limit_price, **common)
        if otype == OrderType.STOP:
            return requests.StopOrderRequest(stop_price=order.stop_price, **common)
        if otype == OrderType.STOP_LIMIT:
            return requests.StopLimitOrderRequest(
                limit_price=order.limit_price, stop_price=order.stop_price, **common)
        if otype == OrderType.TRAILING_STOP:
            raise OrderRejectedError(order.order_id, "Trailing-stop orders are not supported.")
        return requests.MarketOrderRequest(**common)

    # A rejection is final, and an ambiguous error is settled by adopting the order
    # by client id, so only a lost connection is retried. reraise keeps callers
    # seeing OrderRejectedError rather than tenacity's RetryError.
    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10),
           retry=retry_if_not_exception_type((OrderRejectedError, OrderOutcomeUnknownError)),
           reraise=True)
    def submit_order(self, order: Order) -> Order:
        with self._order_lock:
            return self._submit_order(order)

    def _submit_order(self, order: Order) -> Order:
        self._require_connection()
        self._check_real_money(order)      # before stops are released for this order
        self._block_while_unknown(order)
        order.client_id = order.client_id or new_client_id()
        self._release_stops(order)
        # Read after the stops are gone: one may have filled since the engine
        # decided, and Alpaca would take a sale of unheld shares as a short.
        if order.side == OrderSide.SELL and not self._allow_short \
                and not self._only_reduces(order):
            order.status = OrderStatus.REJECTED
            raise OrderRejectedError(
                order.order_id,
                f"Alpaca does not show {order.quantity:g} {order.symbol} to sell")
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

            elif not float(order.quantity).is_integer():
                self._whole_shares_if_required(order)

            bracket = self._use_bracket(order)
            request = self._build_request(order, bracket)
        except OrderRejectedError:
            order.status = OrderStatus.REJECTED
            raise
        except Exception as exc:          # nothing has been sent yet
            raise self._refused(order, exc) from exc

        try:
            raw = self._api.submit_order(order_data=request)
        except Exception as exc:
            state = self._lookup(order)
            if state == "found":
                logger.warning(
                    f"Alpaca submit for {order.symbol} errored ({type(exc).__name__}) but the "
                    f"order exists (client id {order.client_id}); adopting it, not resubmitting."
                )
                return order
            if _is_refusal(exc):
                raise self._refused(order, exc) from exc
            order.broker_exits = bracket
            order.status = OrderStatus.PENDING
            with self._unsettled_lock:
                self._unsettled[order.client_id or ""] = (order, self._monotonic())
            logger.error(
                f"Alpaca submit for {order.symbol} {order.side.value} has an unknown outcome "
                f"({type(exc).__name__}: {exc}); no further order for it until settled."
            )
            raise OrderOutcomeUnknownError(order.order_id, str(exc)) from exc
        order.broker_exits = bracket
        order.order_id     = str(raw.id)
        order.status       = OrderStatus.SUBMITTED
        order.submitted_at = datetime.now(UTC)
        return order

    def _whole_shares_if_required(self, order: Order) -> None:
        """
        Some stocks can't be bought in parts, and Alpaca refuses a fractional
        order for them. Round such a buy down to whole shares, never up: the
        quantity was sized to fit the risk limits.
        """
        try:
            asset = self._api.get_asset(order.symbol)
        except Exception as exc:  # noqa: BLE001 - send as sized; Alpaca decides
            logger.warning(f"Could not check whether {order.symbol} is fractionable: {exc}")
            return
        if getattr(asset, "fractionable", True):
            return
        whole = float(int(order.quantity))
        if whole < 1:
            raise OrderRejectedError(
                order.order_id,
                f"{order.symbol} can't be bought in parts and the order is for less "
                "than one share.",
            )
        logger.info(f"{order.symbol} can't be bought in parts: "
                    f"{order.quantity:g} rounded down to {whole:g} shares.")
        order.quantity = whole

    def _refused(self, order: Order, exc: Exception) -> OrderRejectedError:
        order.status = OrderStatus.REJECTED
        logger.error(
            f"Alpaca submit_order failed for {order.symbol} {order.side.value}: "
            f"{type(exc).__name__}: {exc}"
        )
        return OrderRejectedError(order.order_id, str(exc))

    def _block_while_unknown(self, order: Order) -> None:
        """Raise unless every unknown order for this symbol is settled, or ``order``
        only sells down what is really held while the unknown one was a buy."""
        self._settle(order.symbol)
        with self._unsettled_lock:
            waiting = [o for o, _ in self._unsettled.values() if o.symbol == order.symbol]
        if not waiting:
            return
        held = self.get_position(order.symbol)
        if (held is not None and order.side != held.side
                and order.quantity <= held.quantity + 1e-9
                and all(o.side != order.side for o in waiting)):
            return
        raise OrderOutcomeUnknownError(
            order.order_id, f"an earlier {order.symbol} order is still unsettled")

    def settle_unknown(self) -> list[tuple[Order, bool]]:
        """
        Look up orders whose outcome was unknown. Returns those settled since
        the last call as ``(order, filled)``; ``filled`` False means nothing
        was bought or sold.
        """
        self._settle(None)
        with self._unsettled_lock:
            settled, self._settled = self._settled, []
        return settled

    def _settle(self, symbol: str | None) -> None:
        with self._unsettled_lock:
            waiting = [(k, o, t) for k, (o, t) in self._unsettled.items()
                       if symbol is None or o.symbol == symbol]
        for key, order, since in waiting:
            state = self._lookup(order)
            if state == "found" and order.filled_qty > 0:
                filled = True
            elif state == "found" and order.status in (
                    OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.EXPIRED):
                filled = False
            elif state == "missing" and self._monotonic() - since >= UNKNOWN_GRACE_SECONDS:
                order.status, filled = OrderStatus.REJECTED, False
            else:
                continue
            with self._unsettled_lock:
                if self._unsettled.pop(key, None) is None:
                    continue          # another thread settled it first
                self._settled.append((order, filled))
            logger.warning(f"Unknown {order.symbol} order settled: "
                           f"{'filled' if filled else 'nothing filled'}")

    def _use_bracket(self, order: Order) -> bool:
        return (self._bracket and order.order_type == OrderType.MARKET
                and order.stop_loss is not None and order.take_profit is not None
                and float(order.quantity).is_integer() and order.quantity >= 1)

    def close_position(self, symbol: str, notes: str = "") -> Order | None:
        """Cancel the symbol's open orders (stops, bracket legs holding the shares) first."""
        with self._order_lock:
            try:
                for o in self.get_open_orders(symbol):
                    self._cancel_and_wait(o.order_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Could not cancel open orders for {symbol} before closing: {exc}")
            return super().close_position(symbol, notes=notes)

    def close_all_positions(self) -> list[Order]:
        """Close every position; one failure must not leave the rest open."""
        closed: list[Order] = []
        for position in self.get_positions():
            try:
                order = self.close_position(position.symbol, notes="close_all")
            except Exception as exc:  # noqa: BLE001
                logger.critical(f"Could not close {position.symbol}: {exc}")
                continue
            if order is not None:
                closed.append(order)
        return closed

    # ── Day stops held at Alpaca ─────────────────────────────

    def _cancel_and_wait(self, order_id: str) -> OrderStatus | None:
        """Cancel and confirm. Returns the final status, or None if not confirmed."""
        self.cancel_order(order_id)
        for attempt in range(10):
            try:
                status = self.get_order_status(order_id).status
            except Exception:
                return None
            if status in _DONE:
                return status
            self._sleep(0.2 * (attempt + 1) if attempt < 3 else 0.6)
        return None

    def _release_stops(self, order: Order) -> None:
        """
        Cancel the symbol's day stop before any other order. Alpaca holds a
        resting stop's shares (no second sell) and refuses a buy against it as
        a possible wash trade. ``sync_protective_stops`` puts it back. Runs with
        the setting off too: a stop from before may still hold the shares.
        """
        if (order.client_id or "").startswith(STOP_PREFIX):
            return
        try:
            stops = [o for o in self.get_open_orders(order.symbol)
                     if (o.client_id or "").startswith(STOP_PREFIX)]
        except Exception as exc:  # noqa: BLE001 - Alpaca still refuses the order itself
            logger.warning(f"Could not list {order.symbol} stops before ordering: {exc}")
            return
        for stop in stops:
            if self._cancel_and_wait(stop.order_id) == OrderStatus.FILLED:
                order.status = OrderStatus.REJECTED
                raise OrderRejectedError(order.order_id,
                                         "the stop at Alpaca has just sold this position")

    def sync_protective_stops(self, levels: dict[str, float]) -> int:
        """
        Make the stops at Alpaca match ``levels`` (symbol -> stop price) for
        the long positions held. Returns how many were placed. Stops for
        anything no longer held or no longer wanted are cancelled.

        With lasting stops on, whole shares get a good-till-cancelled stop, which
        still works if this computer is off tomorrow. Alpaca only takes a day
        order for part of a share, so 1.4 shares rest as a lasting stop on 1 and
        a day stop on 0.4. The two together never exceed what is held.

        With stops at Alpaca off, any of ours still resting are cancelled.
        """
        with self._order_lock:
            return self._sync_stops(levels if self._day_stops else {})

    def _sync_stops(self, levels: dict[str, float]) -> int:
        self._require_connection()

        # Orders first, positions second: a stop that fills between the two reads
        # must never leave us placing a new one for shares already sold.
        resting = self.get_open_orders()
        held = {p.symbol: p for p in self.get_positions() if p.side == OrderSide.BUY}
        ours: dict[str, list[Order]] = {}
        busy: set[str] = set()
        for o in resting:
            if (o.client_id or "").startswith(STOP_PREFIX):
                if o.symbol in held and o.symbol in levels:
                    ours.setdefault(o.symbol, []).append(o)
                else:
                    self.cancel_order(o.order_id)
            else:
                busy.add(o.symbol)       # a sell in progress, or a bracket leg
        with self._unsettled_lock:
            busy.update(o.symbol for o, _ in self._unsettled.values())

        placed = 0
        for symbol, position in held.items():
            if symbol not in levels or symbol in busy:
                continue
            price = round(levels[symbol], 2)
            whole = float(int(position.quantity + 1e-9)) if self._lasting_stops else 0.0
            part = round(position.quantity - whole, 9)
            wanted = {lasting: qty for lasting, qty in ((True, whole), (False, part))
                      if qty > 1e-9}
            kept: set[bool] = set()
            stale: list[Order] = []
            for o in ours.get(symbol, []):
                lasting = o.time_in_force == "gtc"
                if (lasting not in kept and lasting in wanted
                        and abs((o.stop_price or 0.0) - price) < 0.005
                        and abs(o.quantity - wanted[lasting]) < 1e-6
                        and not (lasting and _due_for_renewal(o))):
                    kept.add(lasting)
                else:
                    stale.append(o)
            # Until a cancel is confirmed its shares are still spoken for, and
            # one that has filled has sold them: place nothing this time.
            cancelled = [self._cancel_and_wait(o.order_id) for o in stale]
            if any(status != OrderStatus.CANCELLED for status in cancelled):
                continue
            for lasting, qty in wanted.items():
                if lasting not in kept:
                    placed += self._place_stop(symbol, qty, price, lasting)
        return placed

    def _place_stop(self, symbol: str, qty: float, price: float, lasting: bool) -> int:
        """Rest one stop. A refused lasting stop falls back to a day stop."""
        from alpaca.trading import enums, requests

        tif = enums.TimeInForce.GTC if lasting else enums.TimeInForce.DAY
        try:
            self._api.submit_order(order_data=requests.StopOrderRequest(
                symbol=symbol, qty=qty, side=enums.OrderSide.SELL,
                time_in_force=tif, stop_price=price,
                client_order_id=f"{STOP_PREFIX}{new_client_id()}",
            ))
            return 1
        except Exception as exc:  # e.g. price already past the stop: the engine sells
            logger.warning(f"No {tif.value} stop placed at Alpaca for {qty:g} {symbol} "
                           f"at {price}: {exc}")
            # Only on a clear refusal: after a lost reply the stop may be resting.
            if lasting and _is_refusal(exc):
                return self._place_stop(symbol, qty, price, False)
            return 0

    def get_recent_orders(self, since: datetime) -> list[Order]:
        """All orders since ``since``, oldest first, bracket legs flattened after their parent."""
        self._require_connection()
        from alpaca.common.enums import Sort
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest

        raws = self._api.get_orders(filter=GetOrdersRequest(
            status=QueryOrderStatus.ALL, after=since, nested=True, limit=500,
            direction=Sort.ASC,
        ))
        out: list[Order] = []
        for raw in raws:
            out.append(self._convert_order(raw))
            out.extend(self._convert_order(leg) for leg in (getattr(raw, "legs", None) or []))
        return out

    def _lookup(self, order: Order) -> str:
        """Find ``order`` by client id: "found" (and updated), "missing" or "unknown"."""
        if not order.client_id:
            return "unknown"
        try:
            found = self._convert_order(self._api.get_order_by_client_id(order.client_id))
        except Exception as exc:
            return "missing" if _status_code(exc) == 404 else "unknown"
        order.order_id = found.order_id
        order.status = found.status
        order.filled_qty = found.filled_qty
        order.filled_price = found.filled_price
        order.submitted_at = found.submitted_at or datetime.now(UTC)
        return "found"

    def cancel_order(self, order_id: str) -> bool:
        self._require_connection()
        try:
            self._api.cancel_order_by_id(order_id)
            return True
        except Exception:
            return False

    def get_order_status(self, order_id: str) -> Order:
        self._require_connection()
        return self._convert_order(self._api.get_order_by_id(order_id))

    def get_open_orders(self, symbol: str | None = None) -> list[Order]:
        self._require_connection()
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest

        raws = self._api.get_orders(filter=GetOrdersRequest(
            status=QueryOrderStatus.OPEN, symbols=[symbol] if symbol else None,
        ))
        orders = [self._convert_order(o) for o in raws]
        if symbol:
            orders = [o for o in orders if o.symbol == symbol]
        return orders

    def _convert_order(self, raw: Any) -> Order:
        def num(name: str) -> float | None:
            v = getattr(raw, name, None)
            return float(v) if v not in (None, "") else None

        otype = _val(getattr(raw, "order_type", None) or getattr(raw, "type", None))
        return Order(
            symbol       = raw.symbol,
            side         = OrderSide(_val(raw.side)),
            quantity     = num("qty") or 0.0,
            order_type   = _TYPE_MAP.get(otype, OrderType.MARKET),
            limit_price  = num("limit_price"),
            stop_price   = num("stop_price"),
            status       = _STATUS_MAP.get(_val(raw.status), OrderStatus.PENDING),
            order_id     = str(raw.id),
            filled_qty   = num("filled_qty") or 0.0,
            filled_price = num("filled_avg_price") or None,
            client_id    = getattr(raw, "client_order_id", None),
            submitted_at = _as_dt(getattr(raw, "submitted_at", None)),
            filled_at    = _as_dt(getattr(raw, "filled_at", None)),
            time_in_force = str(_val(getattr(raw, "time_in_force", None)) or "day"),
        )

    # ── Market Data ──────────────────────────────────────────

    @staticmethod
    def _timeframe(timeframe: TimeFrame) -> Any:
        from alpaca.data.timeframe import TimeFrame as AlpacaTimeFrame
        from alpaca.data.timeframe import TimeFrameUnit as U

        table = {
            TimeFrame.M1:  (1, U.Minute),
            TimeFrame.M5:  (5, U.Minute),
            TimeFrame.M15: (15, U.Minute),
            TimeFrame.M30: (30, U.Minute),
            TimeFrame.H1:  (1, U.Hour),
            TimeFrame.H4:  (4, U.Hour),
            TimeFrame.D1:  (1, U.Day),
            TimeFrame.W1:  (1, U.Week),
        }
        amount, unit = table.get(timeframe, (1, U.Day))
        return AlpacaTimeFrame(amount, unit)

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
        from alpaca.data.enums import Adjustment
        from alpaca.data.requests import StockBarsRequest

        params: dict[str, Any] = {
            "symbol_or_symbols": symbol,
            "timeframe": self._timeframe(timeframe),
            "start": start,
            "end": end or datetime.now(UTC),
            "limit": limit or 1000,
            "adjustment": Adjustment.ALL,
        }
        if self._data_feed:
            params["feed"] = self._data_feed
        bars = self._data.get_stock_bars(StockBarsRequest(**params)).df
        cols = ["open", "high", "low", "close", "volume"]
        if bars.empty:
            return pd.DataFrame(columns=cols, index=pd.DatetimeIndex([], tz="UTC"))
        if isinstance(bars.index, pd.MultiIndex):      # (symbol, timestamp)
            bars = bars.xs(symbol, level=0)
        bars.index = pd.to_datetime(bars.index, utc=True)
        return bars[cols]

    def get_latest_price(self, symbol: str) -> float:
        self._require_connection()
        from alpaca.data.requests import StockLatestTradeRequest

        params: dict[str, Any] = {"symbol_or_symbols": symbol}
        if self._data_feed:
            params["feed"] = self._data_feed
        trades = self._data.get_stock_latest_trade(StockLatestTradeRequest(**params))
        return float(trades[symbol].price)

    def get_latest_quotes(self, symbols: list[str]) -> dict[str, tuple[float, datetime]]:
        """Last trade and its time for several symbols, in one request."""
        self._require_connection()
        from alpaca.data.requests import StockLatestTradeRequest

        params: dict[str, Any] = {"symbol_or_symbols": symbols}
        if self._data_feed:
            params["feed"] = self._data_feed
        trades = self._data.get_stock_latest_trade(StockLatestTradeRequest(**params))
        out: dict[str, tuple[float, datetime]] = {}
        for symbol, trade in trades.items():
            at = _as_dt(getattr(trade, "timestamp", None))
            if at is not None:
                out[symbol] = (float(trade.price), at)
        return out

    def get_asset_info(self, symbol: str) -> AssetInfo:
        self._require_connection()
        asset = self._api.get_asset(symbol)
        asset_class = _val(getattr(asset, "asset_class", None)) or "us_equity"
        return AssetInfo(
            symbol      = asset.symbol,
            name        = asset.name or asset.symbol,
            asset_class = AssetClass.CRYPTO if asset_class == "crypto" else AssetClass.STOCK,
            exchange    = str(_val(asset.exchange)),
            tradeable   = bool(asset.tradable),
            marginable  = bool(asset.marginable),
            shortable   = bool(asset.shortable),
        )
