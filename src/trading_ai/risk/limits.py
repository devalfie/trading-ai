"""
trading_ai.risk.limits
======================
Hard trading limits that sit *after* the strategy-level RiskManager and
*before* the broker. Every order the engine wants to send passes through
``PreTradeGate.check``; nothing reaches the broker without it.

Two pieces:

* ``PreTradeGate``  — per-order checks: symbol allow-list, order value,
  resulting position value, gross exposure, order rate (per minute and per
  day) and a price band against the last traded price. Orders that only
  shrink an existing position are always allowed, so the system can always
  get *out* of risk.
* ``CircuitBreaker`` — account-level checks run every cycle: daily loss and
  drawdown from peak. When it trips the engine pauses itself and stays
  paused until an operator resumes it.

Limits come from environment variables (see ``TradingLimits.from_env``) so
they can be tightened on the server without a code change. They can't be
loosened past the hard ceilings in ``trading_ai.risk.policy``.
"""

from __future__ import annotations

import math
import os
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from trading_ai.core.models import Order, OrderSide, PortfolioSnapshot, Position
from trading_ai.risk import policy

ENV_PREFIX = "TRADING_LIMIT_"


@dataclass(frozen=True)
class TradingLimits:
    """Hard limits. Money values are in account currency."""

    max_order_value: float = 25_000.0        # notional of a single order
    max_position_value: float = 50_000.0     # notional of one symbol after the order
    max_gross_exposure: float = 1.0          # sum(|position value|) / equity after the order
    max_orders_per_minute: int = 10
    max_orders_per_day: int = 200
    price_band_pct: float = 0.05             # reject if order price is >5% from last price
    daily_loss_limit_pct: float = 0.03       # circuit breaker: equity down 3% on the day
    max_drawdown_pct: float = 0.10           # circuit breaker: equity 10% below peak
    allowed_symbols: frozenset[str] | None = None  # None = any symbol

    def __post_init__(self) -> None:
        for name in ("max_order_value", "max_position_value", "max_gross_exposure",
                     "price_band_pct", "daily_loss_limit_pct", "max_drawdown_pct"):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be positive")
        if self.max_orders_per_minute < 1 or self.max_orders_per_day < 1:
            raise ValueError("order rate limits must be at least 1")
        for name, ceiling in (("max_gross_exposure", policy.MAX_GROSS_EXPOSURE),
                              ("daily_loss_limit_pct", policy.MAX_BREAKER_DAILY_LOSS),
                              ("max_drawdown_pct", policy.MAX_DRAWDOWN)):
            object.__setattr__(self, name, policy.clamp(name, getattr(self, name), ceiling))
        for name in ("max_order_value", "max_position_value", "price_band_pct"):
            if not math.isfinite(getattr(self, name)):
                raise ValueError(f"{name} must be a finite number")

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> TradingLimits:
        """Read ``TRADING_LIMIT_<FIELD>`` overrides, e.g. TRADING_LIMIT_MAX_ORDER_VALUE=5000."""
        env = dict(os.environ) if env is None else env
        kwargs: dict[str, Any] = {}
        for f in cls.__dataclass_fields__.values():
            raw = env.get(ENV_PREFIX + f.name.upper())
            if raw is None or raw.strip() == "":
                continue
            raw = raw.strip()
            if f.name == "allowed_symbols":
                syms = frozenset(s.strip().upper() for s in raw.split(",") if s.strip())
                kwargs[f.name] = syms or None
            elif f.name.startswith("max_orders"):
                kwargs[f.name] = int(raw)
            else:
                kwargs[f.name] = float(raw)
        return cls(**kwargs)

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["allowed_symbols"] = sorted(self.allowed_symbols) if self.allowed_symbols else None
        return d


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    check: str = "ok"
    reason: str = ""


@dataclass(frozen=True)
class Rejection:
    at: datetime
    symbol: str
    side: str
    quantity: float
    check: str
    reason: str


def _signed_qty(pos: Position | None) -> float:
    if pos is None:
        return 0.0
    return pos.quantity if pos.side == OrderSide.BUY else -abs(pos.quantity)


class PreTradeGate:
    """Final per-order check before the broker. Thread-safe."""

    def __init__(self, limits: TradingLimits | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 today: Callable[[], date] | None = None,
                 history: int = 100) -> None:
        self.limits = limits or TradingLimits()
        self._clock = clock
        self._today = today or (lambda: datetime.now(UTC).date())
        self._lock = threading.Lock()
        self._recent: deque[float] = deque()        # submit times in the last minute
        self._day: date | None = None
        self._day_count = 0
        self._rejections: deque[Rejection] = deque(maxlen=history)

    # ── main check ──────────────────────────────────────────

    def check(self, order: Order, price: float | None,
              portfolio: PortfolioSnapshot) -> GateDecision:
        decision = self._evaluate(order, price, portfolio)
        if not decision.allowed:
            with self._lock:
                self._rejections.append(Rejection(
                    at=datetime.now(UTC), symbol=order.symbol,
                    side=order.side.value, quantity=order.quantity,
                    check=decision.check, reason=decision.reason,
                ))
        return decision

    def _evaluate(self, order: Order, price: float | None,
                  portfolio: PortfolioSnapshot) -> GateDecision:
        lim = self.limits
        if order.quantity <= 0:
            return GateDecision(False, "quantity", "order quantity must be positive")

        positions = {p.symbol: p for p in portfolio.positions}
        current = _signed_qty(positions.get(order.symbol))
        delta = order.quantity if order.side == OrderSide.BUY else -order.quantity
        after = current + delta

        # Shrinking (or exactly closing) a position is always allowed:
        # the gate must never trap the account in a position.
        reduces = abs(after) < 1e-9 or (after * current > 0 and abs(after) <= abs(current))
        if current != 0 and reduces:
            return GateDecision(True, "reduces_position")

        if lim.allowed_symbols is not None and order.symbol.upper() not in lim.allowed_symbols:
            return GateDecision(False, "symbol_allow_list",
                                f"{order.symbol} is not in the allowed symbol list")

        last = self._last_price(order.symbol, positions, price)
        if last is None or last <= 0:
            return GateDecision(False, "no_price", f"no reference price for {order.symbol}")

        ref = order.limit_price or order.stop_price
        if ref is not None and abs(ref - last) / last > lim.price_band_pct:
            return GateDecision(False, "price_band",
                                f"order price {ref:.4f} is more than {lim.price_band_pct:.0%} "
                                f"from last price {last:.4f}")

        order_value = order.quantity * (ref or last)
        if order_value > lim.max_order_value:
            return GateDecision(False, "max_order_value",
                                f"order value {order_value:,.2f} exceeds {lim.max_order_value:,.2f}")

        position_value = abs(after) * last
        if position_value > lim.max_position_value:
            return GateDecision(False, "max_position_value",
                                f"{order.symbol} position would be {position_value:,.2f}, "
                                f"limit {lim.max_position_value:,.2f}")

        if portfolio.equity <= 0:
            return GateDecision(False, "no_equity", "account equity is zero or negative")
        others = {s: abs(p.market_value) for s, p in positions.items() if s != order.symbol}
        total_after = (sum(others.values()) + position_value) / portfolio.equity
        # T-bill ETFs are cash: they don't use up the exposure limit, but
        # nothing may take the account into margin.
        invested = sum(v for s, v in others.items() if not policy.is_cash_sweep(s))
        if not policy.is_cash_sweep(order.symbol):
            invested += position_value
        gross_after = invested / portfolio.equity
        if total_after > policy.MAX_GROSS_EXPOSURE + 1e-9:
            return GateDecision(False, "max_gross_exposure",
                                f"all positions would be {total_after:.0%} of equity; "
                                "no margin is allowed")
        if gross_after > lim.max_gross_exposure:
            return GateDecision(False, "max_gross_exposure",
                                f"gross exposure would be {gross_after:.0%} of equity, "
                                f"limit {lim.max_gross_exposure:.0%}")

        blocked = self._envelope(order, last, position_value, others, portfolio.equity)
        if blocked is not None:
            return blocked

        with self._lock:
            self._roll()
            if len(self._recent) >= lim.max_orders_per_minute:
                return GateDecision(False, "orders_per_minute",
                                    f"already {len(self._recent)} orders in the last minute")
            if self._day_count >= lim.max_orders_per_day:
                return GateDecision(False, "orders_per_day",
                                    f"already {self._day_count} orders today")

        return GateDecision(True)

    @staticmethod
    def _envelope(order: Order, last: float, position_value: float,
                  others: dict[str, float], equity: float) -> GateDecision | None:
        """The hard ceilings, checked again here whatever sized the order."""
        if policy.is_cash_sweep(order.symbol):
            return None
        slack = 1 + 1e-6
        ceiling = policy.weight_ceiling(order.symbol)
        if position_value > ceiling * equity * slack:
            return GateDecision(False, "max_position_weight",
                                f"{order.symbol} would be {position_value / equity:.1%} of "
                                f"equity, ceiling {ceiling:.0%}")
        distance = (abs(last - order.stop_loss) if order.stop_loss is not None
                    else last * policy.UNKNOWN_STOP_DISTANCE)
        loss = order.quantity * distance
        if loss > policy.MAX_LOSS_AT_STOP * equity * slack:
            return GateDecision(False, "max_loss_at_stop",
                                f"{order.symbol} could lose {loss:,.2f} at its stop, ceiling "
                                f"{policy.MAX_LOSS_AT_STOP * equity:,.2f}")
        sector = policy.sector_of(order.symbol)
        if sector is not None:
            total = position_value + sum(v for s, v in others.items()
                                         if policy.sector_of(s) == sector)
            if total > policy.MAX_SECTOR_WEIGHT * equity * slack:
                return GateDecision(False, "max_sector_weight",
                                    f"{sector} sector would be {total / equity:.1%} of equity, "
                                    f"ceiling {policy.MAX_SECTOR_WEIGHT:.0%}")
        return None

    def record_submission(self) -> None:
        """Count an order that actually went to the broker."""
        with self._lock:
            self._roll()
            self._recent.append(self._clock())
            self._day_count += 1

    # ── reporting ───────────────────────────────────────────

    def usage(self) -> dict[str, int]:
        with self._lock:
            self._roll()
            return {"orders_last_minute": len(self._recent), "orders_today": self._day_count}

    def rejections(self, limit: int = 50) -> list[Rejection]:
        with self._lock:
            return list(self._rejections)[-limit:][::-1]

    # ── internals ───────────────────────────────────────────

    def _roll(self) -> None:
        now = self._clock()
        while self._recent and now - self._recent[0] >= 60.0:
            self._recent.popleft()
        today = self._today()
        if today != self._day:
            self._day = today
            self._day_count = 0

    @staticmethod
    def _last_price(symbol: str, positions: dict[str, Position],
                    price: float | None) -> float | None:
        if price:
            return price
        pos = positions.get(symbol)
        if pos is not None:
            return pos.last_price or pos.avg_entry_price
        return None


@dataclass
class BreakerState:
    tripped: bool = False
    reason: str | None = None
    tripped_at: datetime | None = None
    day: date | None = None
    day_start_equity: float | None = None
    last_equity: float | None = None      # latest reading; the next day starts from it
    peak_equity: float | None = None
    daily_loss_pct: float = 0.0
    drawdown_pct: float = 0.0
    history: list[str] = field(default_factory=list)


class CircuitBreaker:
    """
    Trips on daily loss or drawdown from peak. Latches until ``reset()``.

    The day's loss is measured from the last equity seen the day before, so an
    overnight gap counts (and daily bars, with one reading a day, work).

    ``reset()`` re-bases the day-start and peak equity at the current
    equity, so the operator consciously accepts losses so far and the
    breaker protects against *further* losses from here.
    """

    def __init__(self, limits: TradingLimits | None = None,
                 today: Callable[[], date] | None = None) -> None:
        self.limits = limits or TradingLimits()
        self._today = today or (lambda: datetime.now(UTC).date())
        self._lock = threading.Lock()
        self._s = BreakerState()

    def update(self, equity: float) -> str | None:
        """Feed the latest equity. Returns the trip reason if it trips *now*."""
        if equity <= 0:
            return None  # broker hiccup / no data — don't trip on garbage
        with self._lock:
            s = self._s
            today = self._today()
            if s.day != today:
                s.day = today
                s.day_start_equity = s.last_equity or equity
            s.last_equity = equity
            if s.peak_equity is None or equity > s.peak_equity:
                s.peak_equity = equity
            start = s.day_start_equity or equity
            s.daily_loss_pct = max(0.0, (start - equity) / start)
            s.drawdown_pct = max(0.0, (s.peak_equity - equity) / s.peak_equity)
            if s.tripped:
                return None
            reason = None
            if policy.reached(s.daily_loss_pct, self.limits.daily_loss_limit_pct):
                reason = (f"daily loss {s.daily_loss_pct:.2%} reached limit "
                          f"{self.limits.daily_loss_limit_pct:.2%}")
            elif policy.reached(s.drawdown_pct, self.limits.max_drawdown_pct):
                reason = (f"drawdown {s.drawdown_pct:.2%} reached limit "
                          f"{self.limits.max_drawdown_pct:.2%}")
            if reason:
                s.tripped, s.reason = True, reason
                s.tripped_at = datetime.now(UTC)
                s.history = (s.history + [f"{s.tripped_at.isoformat()} {reason}"])[-20:]
            return reason

    def reset(self, equity: float | None = None) -> None:
        with self._lock:
            s = self._s
            s.tripped, s.reason, s.tripped_at = False, None, None
            if equity and equity > 0:
                s.day_start_equity = equity
                s.last_equity = equity
                s.peak_equity = equity
                s.daily_loss_pct = s.drawdown_pct = 0.0

    def record_flow(self, amount: float) -> None:
        """A deposit (+) or withdrawal (−) moved equity; it isn't a gain or loss."""
        with self._lock:
            s = self._s
            if s.day_start_equity is not None:
                s.day_start_equity = max(s.day_start_equity + amount, 0.0)
            if s.last_equity is not None:
                s.last_equity = max(s.last_equity + amount, 0.0)
            if s.peak_equity is not None:
                s.peak_equity = max(s.peak_equity + amount, 0.0)

    @property
    def tripped(self) -> bool:
        return self._s.tripped

    def state(self) -> dict[str, Any]:
        with self._lock:
            s = self._s
            return {
                "tripped": s.tripped,
                "reason": s.reason,
                "tripped_at": s.tripped_at,
                "daily_loss_pct": s.daily_loss_pct,
                "drawdown_pct": s.drawdown_pct,
                "day_start_equity": s.day_start_equity,
                "peak_equity": s.peak_equity,
            }
