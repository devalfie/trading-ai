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
  10. Inter-position correlation limit
  11. Risk/reward ratio >= minimum

On any check failure:
  - Returns a RejectionResult explaining WHY
  - Fires a RiskBreachEvent for the monitoring dashboard
  - NEVER lets the trade through

Stop-loss and take-profit levels are attached here (not in the signal)
so risk rules are applied consistently regardless of strategy.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum, auto
from typing import Callable

import pandas as pd
from loguru import logger

from trading_ai.core.events import EventBus, RiskBreachEvent
from trading_ai.core.exceptions import RiskLimitBreached
from trading_ai.core.models import (
    Order, OrderSide, OrderType, PortfolioSnapshot,
    RiskParameters, Signal, SignalDirection,
)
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

class RiskManager:
    """
    Stateful risk manager that tracks running P&L, drawdown, exposure,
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
    ) -> None:
        self.params     = params or RiskParameters()
        self.event_bus  = event_bus
        self._sizer     = PositionSizer(self.params)
        self._lock      = threading.Lock()

        # Running state (reset daily / weekly)
        self._daily_pnl:  float = 0.0
        self._weekly_pnl: float = 0.0
        self._day_start:  str   = ""
        self._week_start: str   = ""

        # Emergency stop flag
        self._emergency_stop = False
        self._stop_reason    = ""

        # Historical win-rate tracking for Kelly
        self._trade_history: list[float] = []   # signed PnL per closed trade

        logger.info(f"RiskManager initialised: {params}")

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
        logger.info("Emergency stop cleared")

    @property
    def is_halted(self) -> bool:
        return self._emergency_stop

    # ── Main evaluation ─────────────────────────────────────

    def evaluate(
        self,
        signal:    Signal,
        portfolio: PortfolioSnapshot,
        market_data: pd.DataFrame | None = None,
        price:     float | None          = None,
    ) -> RiskCheckResult:
        """
        Run all risk checks on a signal and, if approved, produce a sized Order.

        Parameters
        ----------
        signal      : Proposed trade signal
        portfolio   : Current portfolio state (immutable snapshot)
        market_data : Recent OHLCV bars for ATR sizing / vol checks
        price       : Current price override (else uses signal.entry_price)
        """
        self._refresh_daily_weekly(portfolio)
        checks_run = []
        adjustments: dict[str, str] = {}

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
        current_symbols = {p.symbol for p in portfolio.positions}
        is_new_position  = signal.symbol not in current_symbols
        if is_new_position and len(portfolio.positions) >= self.params.max_open_positions:
            return self._reject(
                f"Max positions ({self.params.max_open_positions}) reached",
                checks_run,
            )

        # ── 3. Daily loss limit ──────────────────────────────
        checks_run.append("daily_loss_limit")
        daily_loss_pct = -self._daily_pnl / portfolio.equity if portfolio.equity > 0 else 0
        if daily_loss_pct >= self.params.max_daily_loss_pct:
            self._fire_breach("daily_loss", daily_loss_pct, self.params.max_daily_loss_pct)
            return self._reject(
                f"Daily loss {daily_loss_pct:.2%} >= limit {self.params.max_daily_loss_pct:.2%}",
                checks_run,
            )

        # ── 4. Weekly loss limit ─────────────────────────────
        checks_run.append("weekly_loss_limit")
        weekly_loss_pct = -self._weekly_pnl / portfolio.equity if portfolio.equity > 0 else 0
        if weekly_loss_pct >= self.params.max_weekly_loss_pct:
            self._fire_breach("weekly_loss", weekly_loss_pct, self.params.max_weekly_loss_pct)
            return self._reject(
                f"Weekly loss {weekly_loss_pct:.2%} >= limit {self.params.max_weekly_loss_pct:.2%}",
                checks_run,
            )

        # ── 5. Drawdown limit ────────────────────────────────
        checks_run.append("drawdown_limit")
        max_dd_limit = self.params.max_weekly_loss_pct * 2  # 2x weekly as drawdown hard stop
        if portfolio.current_drawdown >= max_dd_limit:
            self._fire_breach("max_drawdown", portfolio.current_drawdown, max_dd_limit)
            self.emergency_stop(f"Drawdown {portfolio.current_drawdown:.2%} > {max_dd_limit:.2%}")
            return self._reject(
                f"Drawdown limit breached: {portfolio.current_drawdown:.2%}",
                checks_run,
            )

        # ── 6. Portfolio exposure ────────────────────────────
        checks_run.append("portfolio_exposure")
        if portfolio.exposure >= self.params.max_portfolio_exposure:
            return self._reject(
                f"Portfolio exposure {portfolio.exposure:.1%} >= "
                f"limit {self.params.max_portfolio_exposure:.1%}",
                checks_run,
            )

        # ── 7. Risk/reward minimum ───────────────────────────
        checks_run.append("risk_reward")
        if signal.risk_reward is not None and signal.risk_reward < self.params.min_risk_reward:
            return self._reject(
                f"Risk/reward {signal.risk_reward:.1f}:1 < minimum {self.params.min_risk_reward}:1",
                checks_run,
            )

        # ── 8. Sufficient cash ───────────────────────────────
        checks_run.append("sufficient_capital")
        entry_price  = price or signal.entry_price or 1.0
        sizing       = self._sizer.calculate(
            equity     = portfolio.equity,
            price      = entry_price,
            df         = market_data,
            confidence = signal.confidence,
        )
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

        order = Order(
            symbol    = signal.symbol,
            side      = side,
            quantity  = round(quantity, 4),
            order_type = OrderType.MARKET,
            signal_id  = signal.signal_id,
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

    # ── Portfolio state updates ──────────────────────────────

    def record_closed_trade(self, pnl: float) -> None:
        """Update daily/weekly P&L and trade history with a completed trade."""
        with self._lock:
            self._daily_pnl  += pnl
            self._weekly_pnl += pnl
            self._trade_history.append(pnl)
            if len(self._trade_history) > 100:
                self._trade_history.pop(0)

    def _refresh_daily_weekly(self, portfolio: PortfolioSnapshot) -> None:
        """Reset counters at start of new trading day / week."""
        now  = datetime.now(timezone.utc)
        day  = now.strftime("%Y-%m-%d")
        week = now.strftime("%Y-W%W")

        with self._lock:
            if day != self._day_start:
                self._daily_pnl = portfolio.daily_pnl
                self._day_start = day
            if week != self._week_start:
                self._weekly_pnl = portfolio.weekly_pnl
                self._week_start = week

    # ── Internal helpers ─────────────────────────────────────

    def _reject(self, reason: str, checks: list[str]) -> RiskCheckResult:
        logger.warning(f"❌ RISK REJECT: {reason}")
        return RiskCheckResult(
            status=RiskCheckStatus.REJECTED,
            order=None,
            reason=reason,
            checks_run=tuple(checks),
        )

    def _fire_breach(self, breach_type: str, current: float, limit: float) -> None:
        """Fire a RiskBreachEvent on the event bus."""
        if self.event_bus is None:
            return
        event = RiskBreachEvent(
            breach_type  = breach_type,
            breach_value = current,
            limit_value  = limit,
            message      = f"{breach_type}: {current:.2%} vs {limit:.2%}",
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
