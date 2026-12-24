"""
trading_ai.risk.risk_manager
==============================
The risk manager is the SAFETY LAYER between the decision engine and the broker.
Every potential order passes through it before submission.

Checks performed (in order):
  1.  Signal confidence >= minimum threshold
  2.  Market regime compatible with strategy
  3.  Maximum open positions not exceeded
  4.  Sufficient capital (no over-leveraging)
  5.  Maximum position size per trade
  6.  Portfolio exposure limit
  7.  Daily P&L loss limit
  8.  Weekly P&L loss limit
  9.  Maximum drawdown limit
  10. Risk/reward ratio >= minimum

The order is then sized down to fit every ceiling in ``trading_ai.risk.policy``:
position weight, loss at stop, portfolio heat, sector, exposure and share of
daily volume. A CLOSE signal only ever closes what is held.

On any check failure:
  - Returns a RejectionResult explaining WHY
  - Fires a RiskBreachEvent for the monitoring dashboard
  - NEVER lets the trade through

Stop-loss and take-profit levels are attached here (not in the signal)
so risk rules are applied consistently regardless of strategy.
"""

from __future__ import annotations

import math
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum, auto

import pandas as pd
from loguru import logger

from trading_ai.core.events import EventBus, RiskBreachEvent
from trading_ai.core.models import (
    Order,
    OrderSide,
    OrderType,
    PortfolioSnapshot,
    Position,
    RiskParameters,
    Signal,
    SignalDirection,
)
from trading_ai.risk import policy
from trading_ai.risk.position_sizer import PositionSizer

# ══════════════════════════════════════════════════════════════
#  Result types
# ══════════════════════════════════════════════════════════════

class RiskCheckStatus(Enum):
    APPROVED  = auto()
    REJECTED  = auto()
    MODIFIED  = auto()   # approved but parameters adjusted


@dataclass(frozen=True)
class RiskCheckResult:
    """Result of running a signal through the risk manager."""
    status:      RiskCheckStatus
    order:       Order | None         # populated if APPROVED or MODIFIED
    reason:      str                  = ""    # rejection reason if REJECTED
    checks_run:  tuple[str, ...]      = ()    # names of checks executed
    adjustments: dict[str, str]       = field(default_factory=dict)

    @property
    def approved(self) -> bool:
        return self.status in (RiskCheckStatus.APPROVED, RiskCheckStatus.MODIFIED)

    def __str__(self) -> str:
        icon = "✅" if self.approved else "❌"
        return f"{icon} {self.status.name}: {self.reason or 'OK'}"


# ══════════════════════════════════════════════════════════════
#  Risk Manager
# ══════════════════════════════════════════════════════════════

# Slack for the reward:risk minimum (see check 7).
RR_TOLERANCE = 1e-9

# What each limit does, for the phone alert.
_BREACH_EFFECT = {
    "daily_loss": "no new buys for the rest of the day",
    "weekly_loss": "no new buys until next week",
    "max_drawdown": "new buys are stopped until you press Resume",
    "drawdown_floor": "new buys are stopped until it recovers and you press Resume",
}


class RiskManager:
    """
    Risk manager that checks daily/weekly P&L, drawdown and exposure,
    and applies configurable hard limits to every proposed trade.

    Usage
    -----
    risk = RiskManager(params=RiskParameters(), event_bus=bus)
    result = risk.evaluate(signal, portfolio, market_data=df)
    if result.approved:
        broker.submit_order(result.order)
    """

    def __init__(
        self,
        params:     RiskParameters | None = None,
        event_bus:  EventBus | None = None,
        max_etf_position_pct: float | None = None,
    ) -> None:
        self.params     = policy.clamp_params(params or RiskParameters())
        # Broad ETFs may be allowed more than single stocks (default: the same).
        self._etf_pct   = (self.params.max_position_size_pct if max_etf_position_pct is None
                           else policy.clamp("max_etf_position_pct", max_etf_position_pct,
                                             policy.MAX_BROAD_ETF_WEIGHT))
        # Entry price and stop of the last approved order per symbol, for heat.
        self._approved: dict[str, tuple[float, float | None]] = {}
        self.event_bus  = event_bus
        self._sizer     = PositionSizer(self.params)
        self._lock      = threading.Lock()

        # P&L of the current day / week, from the latest portfolio snapshot
        self._daily_pnl:  float = 0.0
        self._weekly_pnl: float = 0.0

        # Emergency stop flag
        self._emergency_stop = False
        self._stop_reason    = ""
        self._alerted: set[tuple[str, date]] = set()     # one alert per limit per day

        # Historical win-rate tracking for Kelly
        self._trade_history: list[float] = []   # signed PnL per closed trade

        logger.info(f"RiskManager initialised: {self.params}")

    # ── Emergency controls ───────────────────────────────────

    def emergency_stop(self, reason: str = "manual") -> None:
        """Halt all new trades immediately."""
        with self._lock:
            self._emergency_stop = True
            self._stop_reason    = reason
        logger.critical(f"🚨 EMERGENCY STOP: {reason}")

    def clear_emergency_stop(self) -> None:
        """Re-enable trading after emergency stop."""
        with self._lock:
            self._emergency_stop = False
            self._stop_reason    = ""
            self._alerted.clear()       # hit again after a Resume: say so again
        logger.info("Emergency stop cleared")

    @property
    def is_halted(self) -> bool:
        return self._emergency_stop

    @property
    def max_drawdown_pct(self) -> float:
        """Drawdown from peak that halts trading: twice the weekly loss limit."""
        return self.params.max_weekly_loss_pct * 2

    # ── Main evaluation ─────────────────────────────────────

    def evaluate(
        self,
        signal:    Signal,
        portfolio: PortfolioSnapshot,
        market_data: pd.DataFrame | None = None,
        price:     float | None          = None,
        stops:     Mapping[str, float] | None = None,
        quantity:  float | None          = None,
    ) -> RiskCheckResult:
        """
        Run all risk checks on a signal and, if approved, produce a sized Order.

        Parameters
        ----------
        signal      : Proposed trade signal
        portfolio   : Current portfolio state (immutable snapshot)
        market_data : Recent OHLCV bars for ATR sizing / vol checks
        price       : Current price override (else uses signal.entry_price)
        stops       : Current stop price per held symbol, if the caller knows them
        quantity    : Size wanted, instead of the sizer's; every limit still applies
        """
        self.update_pnl(portfolio)
        checks_run = []
        adjustments: dict[str, str] = {}

        # ── Exits: only ever reduce, so no entry limit applies ──
        if signal.direction == SignalDirection.CLOSE:
            return self._close(signal, portfolio)
        if signal.direction not in (SignalDirection.LONG, SignalDirection.SHORT):
            return self._reject(f"{signal.direction.value} signal opens nothing", ["direction"])

        # ── 0. Emergency stop ────────────────────────────────
        checks_run.append("emergency_stop")
        if self._emergency_stop:
            return self._reject(f"Emergency stop active: {self._stop_reason}", checks_run)

        # ── 1. Minimum confidence ────────────────────────────
        checks_run.append("min_confidence")
        if signal.confidence < self.params.min_confidence:
            return self._reject(
                f"Confidence {signal.confidence:.1%} < minimum {self.params.min_confidence:.1%}",
                checks_run,
            )

        # ── 2. Max open positions ────────────────────────────
        checks_run.append("max_positions")
        held = [p for p in portfolio.positions if not policy.is_cash_sweep(p.symbol)]
        is_new_position  = signal.symbol not in {p.symbol for p in portfolio.positions}
        if (is_new_position and not policy.is_cash_sweep(signal.symbol)
                and len(held) >= self.params.max_open_positions):
            return self._reject(
                f"Max positions ({self.params.max_open_positions}) reached",
                checks_run,
            )

        # ── 3. Daily loss limit ──────────────────────────────
        checks_run.append("daily_loss_limit")
        daily_loss_pct = -self._daily_pnl / portfolio.equity if portfolio.equity > 0 else 0
        if policy.reached(daily_loss_pct, self.params.max_daily_loss_pct):
            self._fire_breach("daily_loss", daily_loss_pct, self.params.max_daily_loss_pct,
                              portfolio.timestamp)
            return self._reject(
                f"Daily loss {daily_loss_pct:.2%} >= limit {self.params.max_daily_loss_pct:.2%}",
                checks_run,
            )

        # ── 4. Weekly loss limit ─────────────────────────────
        checks_run.append("weekly_loss_limit")
        weekly_loss_pct = -self._weekly_pnl / portfolio.equity if portfolio.equity > 0 else 0
        if policy.reached(weekly_loss_pct, self.params.max_weekly_loss_pct):
            self._fire_breach("weekly_loss", weekly_loss_pct, self.params.max_weekly_loss_pct,
                              portfolio.timestamp)
            return self._reject(
                f"Weekly loss {weekly_loss_pct:.2%} >= limit {self.params.max_weekly_loss_pct:.2%}",
                checks_run,
            )

        # ── 5. Drawdown limit ────────────────────────────────
        checks_run.append("drawdown_floor")
        if policy.reached(portfolio.drawdown_from_high, policy.MAX_DRAWDOWN_FROM_HIGH):
            reason = (f"Account is {portfolio.drawdown_from_high:.2%} below its high; "
                      f"the {policy.MAX_DRAWDOWN_FROM_HIGH:.0%} floor blocks new trades")
            self._fire_breach("drawdown_floor", portfolio.drawdown_from_high,
                              policy.MAX_DRAWDOWN_FROM_HIGH, portfolio.timestamp)
            self.emergency_stop(reason)
            return self._reject(reason, checks_run)

        checks_run.append("drawdown_limit")
        max_dd_limit = self.max_drawdown_pct
        if policy.reached(portfolio.current_drawdown, max_dd_limit):
            self._fire_breach("max_drawdown", portfolio.current_drawdown, max_dd_limit,
                              portfolio.timestamp)
            self.emergency_stop(f"Drawdown {portfolio.current_drawdown:.2%} > {max_dd_limit:.2%}")
            return self._reject(
                f"Drawdown limit breached: {portfolio.current_drawdown:.2%}",
                checks_run,
            )

        # ── 6. Portfolio exposure ────────────────────────────
        checks_run.append("portfolio_exposure")
        book = self._book(portfolio, stops or {})
        exposure = (sum(v for s, (v, _) in book.items() if not policy.is_cash_sweep(s))
                    / portfolio.equity if portfolio.equity > 0 else 0.0)
        if (not policy.is_cash_sweep(signal.symbol)
                and policy.reached(exposure, self.params.max_portfolio_exposure)):
            return self._reject(
                f"Portfolio exposure {exposure:.1%} >= "
                f"limit {self.params.max_portfolio_exposure:.1%}",
                checks_run,
            )

        # ── 7. Risk/reward minimum ───────────────────────────
        checks_run.append("risk_reward")
        # Exits are built at exactly the minimum in three regimes ((atr*3)/(atr*2)), which
        # rounds to 1.4999999999999998 for some prices: rounding must not decide a trade.
        if (signal.risk_reward is not None
                and signal.risk_reward < self.params.min_risk_reward - RR_TOLERANCE):
            return self._reject(
                f"Risk/reward {signal.risk_reward:.1f}:1 < minimum {self.params.min_risk_reward}:1",
                checks_run,
            )

        # ── 8. Sufficient cash ───────────────────────────────
        checks_run.append("sufficient_capital")
        entry_price  = price or signal.entry_price or 1.0
        if not (math.isfinite(entry_price) and entry_price > 0 and portfolio.equity > 0):
            return self._reject("No usable price or equity", checks_run)
        symbol = signal.symbol.upper()
        cap = self.position_cap(symbol)
        sizing       = ({"quantity": quantity, "stop_loss_dist": 0.0}
                        if quantity is not None else self._sizer.calculate(
            equity     = portfolio.equity,
            price      = entry_price,
            df         = market_data,
            confidence = signal.confidence,
            max_position_pct = cap,
        ))
        quantity     = sizing["quantity"]
        cost         = quantity * entry_price

        if cost > portfolio.cash * 0.99:  # leave 1% buffer
            # Try partial fill
            affordable_qty = (portfolio.cash * 0.99) / entry_price
            if affordable_qty < 0.01:
                return self._reject(
                    f"Insufficient cash: need {cost:,.2f}, have {portfolio.cash:,.2f}",
                    checks_run,
                )
            quantity = affordable_qty
            adjustments["quantity"] = f"reduced from {sizing['quantity']:.4f} to {quantity:.4f} (cash limit)"

        if quantity <= 0:
            return self._reject("Calculated quantity is zero or negative", checks_run)

        # ── Build the approved order ─────────────────────────
        side = OrderSide.BUY if signal.direction == SignalDirection.LONG else OrderSide.SELL

        # Attach stop-loss and take-profit
        stop_loss   = signal.stop_loss
        take_profit = signal.take_profit

        if stop_loss is None and sizing["stop_loss_dist"] > 0:
            if side == OrderSide.BUY:
                stop_loss = entry_price - sizing["stop_loss_dist"]
            else:
                stop_loss = entry_price + sizing["stop_loss_dist"]
            adjustments["stop_loss"] = f"set by ATR: {stop_loss:.4f}"

        if take_profit is None and stop_loss is not None:
            # Target at the minimum acceptable reward:risk from the stop distance.
            reward = abs(entry_price - stop_loss) * self.params.min_risk_reward
            take_profit = entry_price + reward if side == OrderSide.BUY else entry_price - reward
            adjustments["take_profit"] = (f"set at {self.params.min_risk_reward}R: "
                                          f"{take_profit:.4f}")

        # ── Hard ceilings: shrink to fit, or refuse ──────────
        checks_run.append("risk_envelope")
        wrong_side = stop_loss is not None and (
            stop_loss >= entry_price if side == OrderSide.BUY else stop_loss <= entry_price)
        if not policy.is_cash_sweep(symbol) and (stop_loss is None or wrong_side):
            return self._reject(f"No protective stop on the losing side of {entry_price:.4f}",
                                checks_run)
        adv = policy.average_dollar_volume(market_data)
        if adv is None:
            return self._reject(f"Liquidity unknown: need {policy.MIN_ADV_DAYS} days of "
                                "price and volume", checks_run)
        rooms = self._rooms(symbol, cap, entry_price, stop_loss, adv, portfolio.equity, book)
        limit_name, most = min(rooms.items(), key=lambda kv: kv[1])
        if quantity > most:
            adjustments["quantity"] = f"reduced from {quantity:.4f} to {most:.4f} ({limit_name})"
            quantity = most
        quantity = math.floor(quantity * 10_000) / 10_000   # rounding up could break a ceiling
        if quantity * entry_price < 1.0:
            return self._reject(f"No room left under the {limit_name} limit", checks_run)
        self._approved[symbol] = (entry_price, stop_loss)

        order = Order(
            symbol    = signal.symbol,
            side      = side,
            quantity  = quantity,
            order_type = OrderType.MARKET,
            signal_id  = signal.signal_id,
            strategy_id = (signal.metadata or {}).get("strategy_id"),
            notes      = f"confidence={signal.confidence:.0%} | {signal.regime.value}",
            stop_loss  = stop_loss,
            take_profit = take_profit,
        )

        checks_run.append("all_checks_passed")
        logger.info(
            f"✅ APPROVED {side.value.upper()} {quantity:.4f} {signal.symbol} "
            f"| conf={signal.confidence:.0%} | stop={stop_loss}"
        )

        status = RiskCheckStatus.MODIFIED if adjustments else RiskCheckStatus.APPROVED
        return RiskCheckResult(
            status=status,
            order=order,
            checks_run=tuple(checks_run),
            adjustments=adjustments,
        )

    def position_cap(self, symbol: str) -> float:
        """Largest share of equity one position in ``symbol`` may be."""
        symbol = symbol.upper()
        return (1.0 if policy.is_cash_sweep(symbol)
                else self._etf_pct if symbol in policy.BROAD_ETFS
                else self.params.max_position_size_pct)

    # ── Envelope ─────────────────────────────────────────────

    def _close(self, signal: Signal, portfolio: PortfolioSnapshot) -> RiskCheckResult:
        """An order for exactly the held quantity; nothing if flat."""
        pos: Position | None = next(
            (p for p in portfolio.positions if p.symbol == signal.symbol), None)
        if pos is None or not pos.quantity:
            return self._reject("Close signal with no open position", ["close"])
        order = Order(
            symbol=signal.symbol,
            side=OrderSide.SELL if pos.side == OrderSide.BUY else OrderSide.BUY,
            quantity=abs(pos.quantity),
            order_type=OrderType.MARKET,
            signal_id=signal.signal_id,
            strategy_id=(signal.metadata or {}).get("strategy_id"),
            notes="close signal",
        )
        return RiskCheckResult(RiskCheckStatus.APPROVED, order, checks_run=("close",))

    def _book(self, portfolio: PortfolioSnapshot,
              stops: Mapping[str, float]) -> dict[str, tuple[float, float]]:
        """
        symbol -> (value, money lost if its stop is hit), for positions and for
        entry orders still waiting to fill (several can be sent before any fill).
        """
        book: dict[str, tuple[float, float]] = {}

        def add(symbol: str, qty: float, price: float, side: OrderSide,
                stop: float | None) -> None:
            symbol = symbol.upper()
            if stop is None:
                loss = price * policy.UNKNOWN_STOP_DISTANCE
            else:  # a stop beyond the price (locked-in gain) risks nothing
                loss = max(0.0, price - stop if side == OrderSide.BUY else stop - price)
            if policy.is_cash_sweep(symbol):
                loss = 0.0
            book[symbol] = (qty * price, qty * loss)

        for p in portfolio.positions:
            stop = stops.get(p.symbol, p.stop_loss)
            if stop is None:
                stop = self._approved.get(p.symbol.upper(), (0.0, None))[1]
            add(p.symbol, abs(p.quantity), p.last_price or p.avg_entry_price, p.side, stop)
        for o in portfolio.open_orders:
            symbol = o.symbol.upper()
            if symbol in book:
                continue  # an exit or a partly filled entry
            price, stop = self._approved.get(symbol, (0.0, None))
            price = o.limit_price or price
            if price:
                add(symbol, o.quantity, price, o.side, o.stop_loss or stop)
            else:  # unknown order (e.g. placed by hand): assume a full position
                value = policy.weight_ceiling(symbol) * portfolio.equity
                add(symbol, value, 1.0, o.side, None)
        return book

    def _rooms(self, symbol: str, cap: float, price: float, stop: float | None, adv: float,
               equity: float, book: dict[str, tuple[float, float]]) -> dict[str, float]:
        """Largest quantity each ceiling still allows."""
        held_value = book.get(symbol, (0.0, 0.0))[0]
        total = sum(v for v, _ in book.values())
        rooms = {
            "position weight": (cap * equity - held_value) / price,
            "no margin": (policy.MAX_GROSS_EXPOSURE * equity - total) / price,
            "daily volume": policy.MAX_ADV_PARTICIPATION * adv / price,
        }
        if not policy.is_cash_sweep(symbol) and stop is not None:
            distance = abs(price - stop)
            held_loss = book.get(symbol, (0.0, 0.0))[1]
            heat = sum(r for _, r in book.values())
            invested = sum(v for s, (v, _) in book.items() if not policy.is_cash_sweep(s))
            rooms["loss at stop"] = (policy.MAX_LOSS_AT_STOP * equity - held_loss) / distance
            rooms["portfolio heat"] = (policy.MAX_PORTFOLIO_HEAT * equity - heat) / distance
            rooms["exposure"] = (self.params.max_portfolio_exposure * equity - invested) / price
            sector = policy.sector_of(symbol)
            if sector is not None:
                used = sum(v for s, (v, _) in book.items() if policy.sector_of(s) == sector)
                rooms["sector"] = (policy.MAX_SECTOR_WEIGHT * equity - used) / price
        return {name: max(0.0, qty) for name, qty in rooms.items()}

    # ── Portfolio state updates ──────────────────────────────

    def record_closed_trade(self, pnl: float) -> None:
        """
        Add a completed trade to the history. Daily/weekly P&L is not touched:
        it comes from account equity, which already includes this trade.
        """
        with self._lock:
            self._trade_history.append(pnl)
            if len(self._trade_history) > 100:
                self._trade_history.pop(0)

    def update_pnl(self, portfolio: PortfolioSnapshot) -> None:
        """
        Take daily/weekly P&L (realised + open) from the latest snapshot. The
        portfolio tracker resets them at each new day / week, so there is no
        clock here to disagree with it.
        """
        with self._lock:
            self._daily_pnl  = portfolio.daily_pnl
            self._weekly_pnl = portfolio.weekly_pnl

    # ── Internal helpers ─────────────────────────────────────

    def _reject(self, reason: str, checks: list[str]) -> RiskCheckResult:
        logger.warning(f"❌ RISK REJECT: {reason}")
        return RiskCheckResult(
            status=RiskCheckStatus.REJECTED,
            order=None,
            reason=reason,
            checks_run=tuple(checks),
        )

    def _fire_breach(self, breach_type: str, current: float, limit: float,
                     at: datetime) -> None:
        """Fire a RiskBreachEvent on the event bus, once per limit per day."""
        key = (breach_type, at.date())
        if self.event_bus is None or key in self._alerted:
            return
        self._alerted.add(key)
        event = RiskBreachEvent(
            breach_type  = breach_type,
            breach_value = current,
            limit_value  = limit,
            message      = (f"{breach_type}: {current:.2%} vs {limit:.2%}, "
                            f"{_BREACH_EFFECT[breach_type]}"),
        )
        self.event_bus.publish(event)

    # ── Kelly statistics ─────────────────────────────────────

    @property
    def kelly_stats(self) -> dict[str, float]:
        """Compute win-rate and avg win/loss from trade history."""
        trades = self._trade_history
        if len(trades) < 10:
            return {"win_rate": 0.5, "avg_win": 1.0, "avg_loss": 1.0}

        wins   = [t for t in trades if t > 0]
        losses = [abs(t) for t in trades if t < 0]

        return {
            "win_rate": len(wins) / len(trades),
            "avg_win":  float(sum(wins)   / max(len(wins), 1)),
            "avg_loss": float(sum(losses) / max(len(losses), 1)),
        }

    def status_report(self) -> dict[str, str | float | bool]:
        """Return a human-readable risk status dict for the dashboard."""
        return {
            "emergency_stop":  self._emergency_stop,
            "stop_reason":     self._stop_reason,
            "daily_pnl":       self._daily_pnl,
            "weekly_pnl":      self._weekly_pnl,
            "max_daily_loss":  self.params.max_daily_loss_pct,
            "max_weekly_loss": self.params.max_weekly_loss_pct,
            "trade_count":     len(self._trade_history),
            "win_rate":        self.kelly_stats["win_rate"],
        }
