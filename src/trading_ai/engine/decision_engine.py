"""
trading_ai.engine.decision_engine
====================================
The Decision Engine is the central coordinator — the "AI brain".

It orchestrates the full trading pipeline:
  1. Receive new bar data (MarketDataEvent)
  2. Run SignalGenerator to produce candidate signals
  3. Pass signals through RiskManager for validation & sizing
  4. Submit approved orders to the broker
  5. Publish events for downstream consumers (portfolio, dashboard)
  6. Attach human-readable explanations to every trade

Thread-safe: designed to run in a background thread or async context.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from typing import Any

import pandas as pd
from loguru import logger

from trading_ai.brokers.base import AbstractBroker
from trading_ai.core.events import (
    EventBus,
    FillEvent,
    MarketDataEvent,
    OrderEvent,
    SignalEvent,
)
from trading_ai.core.exceptions import OrderOutcomeUnknownError
from trading_ai.core.ids import new_client_id
from trading_ai.core.models import (
    MarketRegime,
    Order,
    OrderSide,
    OrderStatus,
    OrderType,
    PortfolioSnapshot,
    Position,
    RiskParameters,
    Signal,
    SignalDirection,
    TimeFrame,
)
from trading_ai.engine.activity import ActivityLog
from trading_ai.engine.exits import ExitConfig, ExitManager, Quote
from trading_ai.engine.reconciliation import Reconciler
from trading_ai.engine.signal_generator import SignalGenerator
from trading_ai.explainability.explainer import TradeExplainer
from trading_ai.risk import policy
from trading_ai.risk.limits import CircuitBreaker, PreTradeGate, TradingLimits
from trading_ai.risk.policy import MAX_DRAWDOWN_FROM_HIGH, reached
from trading_ai.risk.risk_manager import RiskManager

_RESTART_PREFIX = "still paused from before restart: "
# A mark older than this is not what a kill-switch sale expected (checks run each minute).
MARK_MAX_AGE = 180.0
# Ends the saved reason until a kill has closed everything, so a restart carries on.
_KILL_UNFINISHED = " (positions still being closed)"
# While a position can't be closed, tell the phone again this often.
_REMIND_SECONDS = 3600.0

# ══════════════════════════════════════════════════════════════
#  Engine configuration
# ══════════════════════════════════════════════════════════════

@dataclass
class EngineConfig:
    """Tunable parameters for the DecisionEngine."""
    # Data
    primary_timeframe:  TimeFrame      = TimeFrame.H1
    lookback_bars:      int            = 300

    # Trading mode
    paper_mode:         bool           = True         # never submit live orders in paper mode
    trading_enabled:    bool           = True         # execute approved orders when True
    # Off since research log X1-01: shorts lost money in the tuning years and
    # added drawdown. A short signal still closes an open long.
    allow_short:        bool           = False
    close_on_reversal:  bool           = True         # close long on short signal
    # Add to an open position on another same-direction signal (pyramiding).
    # Off: one entry per position; the next entry needs a flat or reversed book.
    add_to_positions:   bool           = False

    # Signal gating
    min_bars_between_signals: int      = 3            # avoid whipsawing
    max_signals_per_day:      int      = 5


# ══════════════════════════════════════════════════════════════
#  Portfolio tracker (lightweight in-engine version)
# ══════════════════════════════════════════════════════════════

@dataclass
class Decision:
    """What the engine would do for one bar (see :meth:`DecisionEngine.decide`)."""
    symbol:       str
    signal:       Signal | None = None
    order:        Order | None = None        # sized, risk-approved entry (not submitted)
    close_reason: str | None = None          # the open position should be closed first
    skipped:      str | None = None          # why there is no order
    risk_result:  Any = None
    portfolio:    Any = None                 # snapshot the risk check used


class _PortfolioTracker:
    """
    Minimal portfolio state tracker embedded in the decision engine.

    Daily and weekly P&L are measured from the last equity seen before the
    current UTC day / ISO week began, so they include the overnight gap (and
    work on daily bars, where equity is read once a day). Until a first roll
    they are measured from the first equity seen. ``now`` is the engine clock.
    """

    def __init__(self, initial_capital: float,
                 now: Callable[[], datetime] | None = None) -> None:
        self.initial_capital = initial_capital
        self.peak_equity     = initial_capital
        # Highest equity actually read (not the configured capital, which may
        # not match the account). Resume never re-bases it: the 20% floor.
        self.high_equity: float | None = None
        self.max_drawdown    = 0.0
        self._now = now or (lambda: datetime.now(UTC))
        self._roll_lock = threading.Lock()   # API threads take snapshots too
        self._day: date | None = None
        self._week: tuple[int, int] | None = None
        self._last_equity: float | None = None
        self._daily_pnl_start: float | None = None
        self._weekly_pnl_start: float | None = None

    def record_flow(self, amount: float) -> None:
        with self._roll_lock:
            self.initial_capital += amount
            self.peak_equity = max(self.peak_equity + amount, 0.0)
            if self.high_equity is not None:
                self.high_equity = max(self.high_equity + amount, 0.0)
            if self._last_equity is not None:
                self._last_equity += amount
            if self._daily_pnl_start is not None:
                self._daily_pnl_start += amount
            if self._weekly_pnl_start is not None:
                self._weekly_pnl_start += amount

    def accept_drawdown(self, equity: float, limit: float) -> float | None:
        """
        If the drawdown has reached ``limit``, measure it from ``equity`` on and
        return the old peak. A smaller drawdown keeps its peak (returns None);
        daily / weekly losses still count.
        """
        old = self.peak_equity
        if equity <= 0 or old - equity < limit * old:
            return None
        self.peak_equity = equity
        return old

    def drawdown_from_high(self, equity: float) -> float:
        high = self.high_equity
        if not high or equity <= 0:
            return 0.0
        return max(0.0, (high - equity) / high)

    def marks(self) -> dict[str, float] | None:
        """Drawdown peak and all-time high, so a restart can't reset either."""
        with self._roll_lock:
            if self.high_equity is None:
                return None
            return {"peak": self.peak_equity, "high": self.high_equity}

    def restore_marks(self, saved: dict[str, Any]) -> None:
        peak, high = float(saved["peak"]), float(saved["high"])
        with self._roll_lock:
            self.peak_equity, self.high_equity = peak, high

    def _roll(self, now: datetime, equity: float) -> None:
        """Start a new day / week if ``now`` is in one, then remember ``equity``."""
        if equity <= 0:
            return  # failed broker read: never a baseline
        with self._roll_lock:
            baseline = equity if self._last_equity is None else self._last_equity
            day, week = now.date(), now.isocalendar()[:2]
            if day != self._day:
                self._day, self._daily_pnl_start = day, baseline
            if week != self._week:
                self._week, self._weekly_pnl_start = week, baseline
            self._last_equity = equity
            self.high_equity = max(self.high_equity or equity, equity)

    def baselines(self) -> dict[str, Any] | None:
        """What a restart needs to keep counting today's and this week's loss."""
        with self._roll_lock:
            if self._day is None:
                return None
            return {"day": self._day.isoformat(), "daily_start": self._daily_pnl_start,
                    "weekly_start": self._weekly_pnl_start, "last_equity": self._last_equity}

    def restore(self, saved: dict[str, Any]) -> None:
        """Continue from saved baselines; the next snapshot rolls them if they are old."""
        day = date.fromisoformat(saved["day"])
        daily, weekly, last = (float(saved[k])
                               for k in ("daily_start", "weekly_start", "last_equity"))
        with self._roll_lock:
            self._day, self._week = day, day.isocalendar()[:2]
            self._daily_pnl_start, self._weekly_pnl_start = daily, weekly
            self._last_equity = last

    def snapshot(self, broker: AbstractBroker) -> PortfolioSnapshot:
        """Pull current account state from broker and build a snapshot."""
        try:
            account   = broker.get_account()
            positions = broker.get_positions()
            open_orders = broker.get_open_orders()
        except Exception as exc:
            logger.warning(f"Failed to fetch broker state: {exc}")
            account     = type("A", (), {"cash": 0, "equity": 0})()
            positions   = []
            open_orders = []

        equity = getattr(account, "equity", 0.0)
        self.peak_equity = max(self.peak_equity, equity)
        current_dd = (self.peak_equity - equity) / self.peak_equity if self.peak_equity > 0 else 0.0
        if equity > 0:      # a failed broker read must not latch a 100% drawdown
            self.max_drawdown = max(self.max_drawdown, current_dd)

        now = self._now()
        self._roll(now, equity)

        return PortfolioSnapshot(
            timestamp       = now,
            cash            = getattr(account, "cash", 0.0),
            equity          = equity,
            positions       = tuple(positions),
            open_orders     = tuple(open_orders),
            total_pnl       = equity - self.initial_capital,
            daily_pnl       = equity - (self._daily_pnl_start or equity),
            weekly_pnl      = equity - (self._weekly_pnl_start or equity),
            max_drawdown    = self.max_drawdown,
            current_drawdown = current_dd,
            drawdown_from_high = self.drawdown_from_high(equity),
        )


# ══════════════════════════════════════════════════════════════
#  Decision Engine
# ══════════════════════════════════════════════════════════════

class DecisionEngine:
    """
    Main trading decision engine.

    Parameters
    ----------
    broker            : Concrete broker (PaperBroker or AlpacaBroker)
    signal_generators : One SignalGenerator per traded symbol
    risk_params       : Risk configuration
    event_bus         : Event bus for pub/sub integration
    config            : Engine configuration
    initial_capital   : Starting capital (for portfolio tracking)
    """

    def __init__(
        self,
        broker:            AbstractBroker,
        signal_generators: dict[str, SignalGenerator],
        risk_params:       RiskParameters | None        = None,
        event_bus:         EventBus | None              = None,
        config:            EngineConfig | None          = None,
        initial_capital:   float                        = 100_000.0,
        limits:            TradingLimits | None         = None,
        exits:             ExitManager | None           = None,
        clock:             Callable[[], datetime] | None = None,
        portfolio_overlay: Any = None,
        max_etf_position_pct: float | None = None,
    ) -> None:
        # Portfolio-level limits (weights, sectors, correlation, vol target);
        # None = off. See trading_ai.portfolio.overlay.
        self._overlay = portfolio_overlay
        self._explanations: Any = None
        # Injectable clock: the simulator replays history through the same
        # cooldown and daily-limit logic.
        self._now: Callable[[], datetime] = clock or (lambda: datetime.now(UTC))
        self._count_day: date | None = None
        self._broker    = broker
        self._generators = signal_generators
        self._bus       = event_bus or EventBus()
        self._config    = config or EngineConfig()
        self._risk      = RiskManager(params=risk_params, event_bus=self._bus,
                                      max_etf_position_pct=max_etf_position_pct)
        self._explainer = TradeExplainer()
        self._portfolio = _PortfolioTracker(initial_capital, now=lambda: self._now())
        self._limits    = limits or TradingLimits()
        # Day-based limits follow the engine clock, so a replay counts orders
        # and daily loss per simulated day instead of per wall-clock day.
        today = lambda: self._now().date()  # noqa: E731
        self._gate      = PreTradeGate(self._limits, today=today, **(
            {} if clock is None else {"clock": lambda: self._now().timestamp()}))  # type: ignore[arg-type]
        self._breaker   = CircuitBreaker(self._limits, today=today)
        self._reconciler: Reconciler | None = None
        self._activity  = ActivityLog()
        self._exits     = exits or ExitManager(ExitConfig())
        self._exits.clock = lambda: self._now()
        self._state_store: Any = None
        self._saved_baselines: dict[str, Any] | None = None
        self._saved_marks: dict[str, float] | None = None
        self._heartbeat_at: float | None = None
        self._heartbeat_max_age: float | None = None
        self._activity.attach(self._bus)
        self._lock      = threading.Lock()
        # One close at a time: the run loop's exit checks vs the API's kill switch.
        self._close_lock = threading.RLock()
        # symbol -> (mark, monotonic time) seen just before a close
        self._close_marks: dict[str, tuple[float, float]] = {}
        # symbol -> (mark, monotonic time) from the latest exit check, so the
        # kill switch knows what it expected without asking the broker first.
        self._seen_marks: dict[str, tuple[float, float]] = {}
        self._close_failed: dict[str, float] = {}   # symbol -> when the phone was last told
        # Closes that failed, retried by retry_closes: symbol -> (reason, protective).
        self._unclosed: dict[str, tuple[str, bool]] = {}
        # "kill" or "exit" from an emergency stop until nothing is held any more.
        self._flatten: str | None = None
        self._flatten_alerted: float | None = None
        self._flatten_entries: set[str] = set()     # entry orders it has tried to cancel
        # Entries whose submit outcome is unknown: client id -> (order, signal).
        self._awaiting: dict[str, tuple[Order, Signal]] = {}
        self._running   = False
        self._paused    = False
        self._pause_reason: str | None = None
        self._paused_at: datetime | None = None

        # Per-symbol state
        self._bars:          dict[str, pd.DataFrame]        = {}
        self._last_signal:   dict[str, datetime | None]     = {s: None for s in signal_generators}
        self._signal_count_today: dict[str, int]            = {}
        self._open_signals:  dict[str, Signal | None]       = {s: None for s in signal_generators}

        # Subscribe to fill events to update risk state
        self._bus.register(FillEvent, self._on_fill)  # type: ignore[arg-type]  # bus dispatches by type

        logger.info(
            f"DecisionEngine ready | mode={'PAPER' if config and config.paper_mode else 'LIVE'} "
            f"| symbols={list(signal_generators.keys())}"
        )

    # ── Public API ───────────────────────────────────────────

    def decide(
        self,
        symbol: str,
        df: pd.DataFrame,
        *,
        close_position: Callable[[str, str], bool | None] | None = None,
        on_signal: Callable[[Signal], None] | None = None,
    ) -> Decision:
        """
        The engine's decision for one closed bar, with no execution side effects:
        cooldown → signal → (paused?) → reversal close → eligibility → risk sizing.

        Nothing is submitted and no engine state changes. Two hooks let a caller
        act at the same points ``on_bar`` does, so live, backtest and simulation
        share one decision path:

        * ``on_signal(signal)`` right after a signal is generated;
        * ``close_position(symbol, reason)`` when the signal reverses the open
          position. It runs before risk sizing, so sizing sees the book after
          the close (as live trading does). Without it the close is only
          reported in ``Decision.close_reason``. Returning False means the
          close failed, and no order is made in the new direction.

        Breaker, pre-trade gate, trading-enabled switch and submission stay in
        :meth:`on_bar` (execution), so callers can't bypass them by accident.
        """
        # The cooldown and daily limit are entry limits: with a position open,
        # still look, because a close signal must get through.
        may_enter = self._can_signal(symbol)
        if not may_enter and self._broker.get_position(symbol) is None:
            return Decision(symbol, skipped="cooldown")
        generator = self._generators.get(symbol)
        if generator is None:
            return Decision(symbol, skipped="no generator")

        signal = generator.generate(df_primary=df)
        if not may_enter and (signal is None or signal.direction != SignalDirection.CLOSE):
            return Decision(symbol, skipped="cooldown")
        if signal is None:
            return Decision(symbol, skipped="no signal")
        if on_signal is not None:
            on_signal(signal)

        # Paused: keep analysing, but place no orders at all
        # (this also skips reversal closes; open positions are left as-is).
        if self._paused:
            return Decision(symbol, signal, skipped="paused")

        decision = Decision(symbol, signal)
        current_pos = self._broker.get_position(symbol)
        # A close only reduces: it is not sized, and no entry limit may stop it.
        if signal.direction == SignalDirection.CLOSE:
            if current_pos is None:
                decision.skipped = "nothing to close"
                return decision
            decision.close_reason = "close signal"
            if close_position is not None and self._config.trading_enabled:
                close_position(symbol, "close signal")
            return decision
        if self._config.close_on_reversal and current_pos is not None and (
            (signal.direction == SignalDirection.LONG and current_pos.side == OrderSide.SELL)
            or (signal.direction == SignalDirection.SHORT and current_pos.side == OrderSide.BUY)
        ):
            decision.close_reason = "reversal signal"
            if close_position is not None and close_position(symbol, "reversal signal") is False:
                decision.skipped = "could not close the old position"
                return decision
        elif (not self._config.add_to_positions and current_pos is not None and (
            (signal.direction == SignalDirection.LONG and current_pos.side == OrderSide.BUY)
            or (signal.direction == SignalDirection.SHORT and current_pos.side == OrderSide.SELL)
        )):
            decision.skipped = "already positioned"
            return decision

        skip = self._eligibility_skip(symbol, signal)
        if skip is not None:
            decision.skipped = skip
            return decision

        portfolio = self._portfolio.snapshot(self._broker)
        if portfolio.equity <= 0:
            # A failed read shows as no money: the risk manager would call that
            # a 100% drawdown and halt until someone pressed Resume.
            decision.skipped = "account unavailable"
            return decision
        risk_result = self._risk.evaluate(
            signal      = signal,
            portfolio   = portfolio,
            market_data = df,
            price       = signal.entry_price,
            stops       = {s: lv["effective_stop"] for s, lv in self._exits.all_levels().items()
                           if lv["effective_stop"] is not None},
        )
        decision.risk_result = risk_result
        decision.portfolio = portfolio
        if not risk_result.approved:
            decision.skipped = f"risk: {risk_result.reason}"
            return decision
        order = risk_result.order
        if self._overlay is not None and order is not None:
            from trading_ai.portfolio.risk_model import returns_from_bars
            price = signal.entry_price or self._safe_price(symbol)
            review = self._overlay.review(order, price, portfolio,
                                          returns_from_bars(dict(self._bars)))
            if review.blocked:
                decision.skipped = f"portfolio: {review.reason}"
                return decision
            if review.modified:
                logger.info(f"Portfolio limits: {symbol} {order.quantity:g} → "
                            f"{review.quantity:g} ({review.reason})")
            order.quantity = review.quantity
        decision.order = order
        return decision

    def attach_explanations(self, store: Any) -> None:
        """Save a plain-English "why" for every order placed (ExplanationStore)."""
        self._explanations = store

    def _eligibility_skip(self, symbol: str, signal: Signal) -> str | None:
        """Why the broker can't take this entry (None = fine or unknown)."""
        if signal.direction not in (SignalDirection.LONG, SignalDirection.SHORT):
            return None
        try:
            asset_info = self._broker.get_asset_info(symbol)
            if not asset_info.tradeable:
                logger.warning(f"{symbol} is not tradeable right now; skipping signal.")
                return "not tradeable"
            if signal.direction == SignalDirection.SHORT:
                if not self._config.allow_short:
                    logger.info("Shorting disabled — signal will not create a new short order.")
                    return "shorting disabled"
                if not asset_info.marginable:
                    logger.warning(
                        f"{symbol} is not marginable; skipping short signal to avoid Alpaca reject."
                    )
                    return "not marginable"
                if not asset_info.shortable:
                    logger.warning(f"Shorting not supported for {symbol}; skipping short signal.")
                    return "not shortable"
        except Exception as exc:
            logger.debug(f"Unable to verify asset tradeability for {symbol}: {exc}")
        return None

    def on_bar(self, symbol: str, df: pd.DataFrame) -> Signal | None:
        """
        Process a new bar for a symbol: :meth:`decide`, then execute.

        Called by the data feed on every new closed bar.
        Returns the Signal if one was emitted, else None.
        """
        with self._lock:
            self._bars[symbol] = df

        d = self.decide(
            symbol, df,
            close_position=lambda sym, why: self._close_position(
                sym, reason=why, protective=False),
            on_signal=lambda sig: self._bus.publish(SignalEvent(signal=sig)),
        )
        signal = d.signal
        if signal is None:
            return None
        if d.skipped == "paused":
            logger.info(f"Engine paused — {symbol} signal recorded, no orders placed.")
            return signal
        if d.order is None:
            if d.skipped and d.skipped.startswith("risk: "):
                logger.debug(f"Signal rejected: {d.skipped[6:]}")
            return signal   # return the signal even if not traded

        order = d.order
        portfolio = d.portfolio
        explanation = self._explainer.explain(signal, order, d.risk_result)
        logger.info(f"\n{explanation}")

        if not self._config.trading_enabled:
            logger.info("Trading disabled — signal generated but order submission skipped.")
            return signal

        # ── Account circuit breaker + hard per-order limits ───
        if self._check_breaker(portfolio):
            return signal
        decision = self._gate.check(order, signal.entry_price or self._safe_price(symbol), portfolio)
        if not decision.allowed:
            logger.warning(f"Pre-trade gate blocked {order.side.value} {order.quantity} "
                           f"{symbol}: {decision.reason}")
            self._activity.record("blocked", f"Blocked {order.side.value.upper()} "
                                  f"{order.quantity:g} {symbol}: {decision.reason}",
                                  level="warning", symbol=symbol, check=decision.check)
            return signal

        # Stable idempotency key: a retried or ambiguous submit can never
        # create a second order at the broker.
        order.client_id = order.client_id or new_client_id()
        if self._explanations is not None:
            self._explanations.save(signal, order, d.risk_result)   # never raises

        self._submit(symbol, order, signal)
        return signal

    def _submit(self, symbol: str, order: Order, signal: Signal) -> str | None:
        """Send an approved order and protect what it buys. Returns why it failed."""
        self._exits.intend(symbol, order.side, signal.entry_price,
                           order.stop_loss, order.take_profit)
        order.expected_price = signal.entry_price
        try:
            submitted = self._broker.submit_order(order)
        except OrderOutcomeUnknownError as exc:
            logger.error(f"Order outcome unknown: {exc}")
            self._activity.record("error", f"Unknown whether the {symbol} order reached the "
                                  "broker; holding further orders for it", level="critical",
                                  symbol=symbol)
            if order.status == OrderStatus.PENDING and order.client_id:
                self._awaiting[order.client_id] = (order, signal)
                self._note_submission(symbol, signal)
            return "outcome unknown"
        except Exception as exc:
            logger.error(f"Order submission failed: {exc}")
            self._exits.forget_intent(symbol)    # definitely not at the broker
            return str(exc) or "submit failed"

        if submitted.status == OrderStatus.REJECTED:
            self._exits.forget_intent(symbol)
        # The order is at the broker: record it before anything that could
        # raise, so a filled position always has its stop and cooldown.
        self._note_submission(symbol, signal)
        self._protect_and_publish(submitted, order, signal)
        return "rejected" if submitted.status == OrderStatus.REJECTED else None

    # ── Fund sleeve (portfolio/sleeve.py) ────────────────────

    def position_cap(self, symbol: str) -> float:
        return self._risk.position_cap(symbol)

    def raise_stop(self, symbol: str, stop: float) -> None:
        """Move a held long's stop up to ``stop``; never down."""
        level = self._exits.levels(symbol)
        if level is None:
            self._exits.set_levels(symbol, OrderSide.BUY, None, stop, None)
        elif level.stop_loss is None or stop > level.stop_loss:
            self._exits.set_levels(symbol, OrderSide.BUY, level.best_price, stop,
                                   level.take_profit, broker_managed=level.broker_managed)

    def trade_sleeve(self, symbol: str, quantity: float, price: float, stop: float,
                     bars: pd.DataFrame | None) -> str | None:
        """
        Buy (``quantity`` > 0) or sell part of a sleeve fund, through the same
        limits as a signal. Returns why nothing was done, or None.
        """
        with self._close_lock:     # the kill switch and stop exits wait their turn
            return self._trade_sleeve(symbol, quantity, price, stop, bars)

    def _trade_sleeve(self, symbol: str, quantity: float, price: float, stop: float,
                      bars: pd.DataFrame | None) -> str | None:
        if self._paused or self._risk.is_halted:
            return "paused"
        if not self._config.trading_enabled:
            return "trading disabled"
        portfolio = self._portfolio.snapshot(self._broker)
        if portfolio.equity <= 0:
            return "account unavailable"
        held = next((p for p in portfolio.positions if p.symbol == symbol), None)
        signal = Signal(
            symbol=symbol, direction=SignalDirection.LONG, confidence=1.0, components=(),
            regime=MarketRegime.UNKNOWN, timestamp=self._now(), risk_reward=None,
            stop_loss=stop, take_profit=None, entry_price=price,
            metadata={"strategy_id": "sleeve"})
        if quantity < 0:      # selling what is held only lowers risk
            if held is None:
                return None
            order = Order(symbol=symbol, side=OrderSide.SELL,
                          quantity=min(-quantity, held.quantity), order_type=OrderType.MARKET,
                          strategy_id="sleeve", notes="sleeve rebalance")
            order.client_id = new_client_id()
            try:
                self._bus.publish(OrderEvent(order=self._broker.submit_order(order),
                                             action="created"))
            except Exception as exc:
                logger.error(f"Sleeve sale of {symbol} failed: {exc}")
                return str(exc) or "submit failed"
            self.raise_stop(symbol, stop)
            return None
        level = self._exits.levels(symbol)
        if held is not None and level is not None and level.stop_loss is not None:
            stop = max(stop, level.stop_loss)
            if stop >= price:
                return "its stop is about to sell it"
            signal = replace(signal, stop_loss=stop)
        result = self._risk.evaluate(
            signal=signal, portfolio=portfolio, market_data=bars, price=price,
            quantity=quantity,
            stops={s: lv["effective_stop"] for s, lv in self._exits.all_levels().items()
                   if lv["effective_stop"] is not None})
        if not result.approved or result.order is None:
            return result.reason or "refused"
        order = result.order
        order.take_profit = None     # the monthly rebalance takes gains, not a target
        order.notes = "sleeve rebalance"
        if self._check_breaker(portfolio):
            return "circuit breaker"
        decision = self._gate.check(order, price, portfolio)
        if not decision.allowed:
            return decision.reason
        order.client_id = new_client_id()
        return self._submit(symbol, order, signal)

    def _note_submission(self, symbol: str, signal: Signal) -> None:
        self._gate.record_submission()
        self._last_signal[symbol] = self._now()
        self._roll_day()
        self._signal_count_today[symbol] = self._signal_count_today.get(symbol, 0) + 1
        self._open_signals[symbol] = signal

    def _protect_and_publish(self, submitted: Order, order: Order, signal: Signal) -> None:
        symbol = order.symbol
        submitted.expected_price = order.expected_price
        try:
            self._exits.set_levels(symbol, order.side,
                                   submitted.filled_price or signal.entry_price,
                                   order.stop_loss, order.take_profit,
                                   broker_managed=submitted.broker_exits,
                                   # An unknown order can be confirmed days later.
                                   as_of=self._last_signal.get(symbol))
        except Exception as exc:
            logger.error(f"Could not set protective exits for {symbol}: {exc}")
            self._activity.record("error", f"Protective exits not set for {symbol}: {exc}",
                                  level="critical", symbol=symbol)
        try:
            self._bus.publish(OrderEvent(order=submitted, action="created"))
        except Exception as exc:
            logger.error(f"Order event publish failed: {exc}")

    def sync_broker_stops(self) -> int:
        """Keep the broker's own stops (if it has them) in step with the exit levels."""
        sync = getattr(self._broker, "sync_protective_stops", None)
        if sync is None:
            return 0
        levels = {s: lv["effective_stop"] for s, lv in self._exits.all_levels().items()
                  if lv["side"] == OrderSide.BUY.value and not lv["broker_managed"]
                  and lv["effective_stop"] is not None and not self._exits.on_hold(s)}
        with self._close_lock:
            try:
                return int(sync(levels))
            except Exception as exc:
                logger.warning(f"Could not update stops at the broker: {exc}")
                return 0

    def settle_unknown(self) -> None:
        """Resolve orders whose outcome was unknown; a filled entry gets its stop."""
        settle = getattr(self._broker, "settle_unknown", None)
        if settle is None:
            return
        with self._close_lock:
            try:
                settled = settle()
            except Exception as exc:
                logger.warning(f"Could not check unsettled orders: {exc}")
                return
            for order, filled in settled:
                entry = self._awaiting.pop(order.client_id or "", None)
                if filled and entry is not None:
                    self._protect_and_publish(order, *entry)
                elif filled:
                    if order.side == OrderSide.SELL and order.expected_price is None:
                        # A close whose answer was lost: the mark it was decided on.
                        order.expected_price = self._recent_mark(order.symbol)
                    self._bus.publish(OrderEvent(order=order, action="created"))

    def process_market_event(self, event: MarketDataEvent) -> None:
        """Handler for MarketDataEvent — called by the event bus."""
        bar = event.bar
        # Retrieve the full DataFrame from bar store
        df = self._bars.get(bar.symbol)
        if df is not None:
            self.on_bar(bar.symbol, df)

    def check_risk(self) -> str | None:
        """Run the account circuit breaker. Call once per cycle, even with no signals."""
        snap = self._portfolio.snapshot(self._broker)
        self._save_baselines()
        return self._breaker_reason if self._check_breaker(snap) else None

    def check_exits(self, only: Callable[[str], bool] | None = None) -> list[str]:
        """
        Enforce stop-loss / take-profit on open positions. Call every cycle.
        Runs even while paused (pause blocks new entries, not protection).
        ``only`` limits which symbols may be sold.
        """
        self.settle_unknown()
        try:
            positions = self._broker.get_positions()
        except Exception as exc:
            logger.warning(f"Exit check skipped, broker unavailable: {exc}")
            return []

        def close(symbol: str, reason: str) -> None:
            self._announce_exit(symbol, reason)
            self._close_position(symbol, reason=reason)

        self._note_marks(positions)
        return self._exits.check(positions, self._safe_price, close, self._report_unprotected,
                                 only)

    def _note_marks(self, positions: list[Position]) -> None:
        now = time.monotonic()
        self._seen_marks = {p.symbol: (p.last_price, now) for p in positions if p.last_price}

    def _recent_mark(self, symbol: str) -> float | None:
        """The mark a close was decided on; an old one is from some other sale."""
        price, at = self._close_marks.get(symbol, (0.0, float("-inf")))
        return price if time.monotonic() - at <= MARK_MAX_AGE else None

    def _announce_exit(self, symbol: str, reason: str) -> None:
        if symbol not in self._close_failed:      # else it is being retried, and was reported
            self._activity.record("exit", f"Closing {symbol}: {reason}", level="warning",
                                  symbol=symbol)

    def _report_unprotected(self, symbol: str) -> None:
        if not policy.is_cash_sweep(symbol):
            # "data_outage" with a symbol is the urgent "stop-loss not being
            # checked" alert; a plain error would not be sent as urgent.
            self._activity.record(
                "data_outage", f"{symbol} is held with no stop-loss. The engine will not sell "
                         "it on its own: check it", level="critical", symbol=symbol)

    def restore_stops(self) -> bool:
        """Attach stops to held positions now. False if the broker can't be read."""
        with self._close_lock:
            try:
                positions = self._broker.get_positions()
            except Exception as exc:
                logger.warning(f"Could not restore stops yet, broker unavailable: {exc}")
                return False
            self._exits.restore(positions, self._report_unprotected)
            return True

    def check_exits_between_bars(self, quotes: Mapping[str, Quote],
                                 now: datetime) -> list[str]:
        """Sell-only stop/target check on fresh quotes; see ExitManager."""
        with self._close_lock:
            try:
                positions = self._broker.get_positions()
            except Exception as exc:
                logger.warning(f"Exit check skipped, broker unavailable: {exc}")
                return []

            def close(symbol: str, reason: str, price: float) -> None:
                self._announce_exit(symbol, reason)
                set_price = getattr(self._broker, "set_price", None)
                if set_price is not None:    # paper broker fills at its last mark
                    set_price(symbol, price)
                self._close_position(symbol, reason=reason)

            self._note_marks(positions)
            return self._exits.check_between_bars(positions, quotes, now, close)

    @property
    def exits(self) -> ExitManager:
        return self._exits

    def kill(self, reason: str = "kill switch") -> None:
        """
        Kill switch: pause, block new trades and flatten every position. What
        can't be closed now is retried (see :meth:`retry_closes`) until nothing
        is held or trading is resumed, across restarts too.
        """
        self._flatten = "kill"
        self.pause(f"KILL: {reason}")
        self._activity.record("kill", f"Kill switch: closing all positions ({reason})",
                              level="critical")
        self.emergency_stop(reason)
        self._save_state()

    def emergency_stop(self, reason: str = "manual") -> None:
        """Halt all trading and close all positions; :meth:`retry_closes` finishes the job."""
        self._risk.emergency_stop(reason)
        logger.critical(f"Emergency stop — closing all positions: {reason}")
        failure = ""
        with self._close_lock:     # not between a sleeve trade's read and its order
            self._flatten = self._flatten or "exit"
            self._flatten_alerted = None
            self._flatten_entries.clear()
            try:
                # From memory only: nothing here may slow the kill.
                fresh = time.monotonic() - MARK_MAX_AGE
                self._close_marks = {s: mark for s, mark in self._seen_marks.items()
                                     if mark[1] >= fresh}
                for order in self._broker.close_all_positions():
                    order.expected_price = self._recent_mark(order.symbol)
                    self._bus.publish(OrderEvent(order=order, action="created"))
            except Exception as exc:
                failure = str(exc)
                logger.error(f"Failed to close positions during emergency stop: {exc}")
            self._report_still_open(failure)

    def _report_still_open(self, failure: str) -> None:
        """
        After closing: cancel orders that would open something new, and tell the
        phone what is still held with no sale on its way. The emergency stop
        ends only when the broker shows no position and no such order.
        """
        now = time.monotonic()
        entries: list[Order] = []
        try:
            # Orders first: a buy that fills between the reads then shows as a position.
            orders = self._broker.get_open_orders()
            sides = {p.symbol: p.side for p in self._broker.get_positions()}
            entries = [o for o in orders if sides.get(o.symbol, o.side) == o.side]
            selling = {o.symbol for o in orders if o.order_type == OrderType.MARKET} \
                - {o.symbol for o in entries}
            left = [s for s in sides if s not in selling
                    # Gone since the list was read: its sell has just filled.
                    and self._broker.get_position(s) is not None]
            done = not (sides or entries or self._awaiting)
        except Exception as exc:
            left, failure = ["any position (the broker can't be read)"], failure or str(exc)
            done = False
        for order in entries:
            if order.order_id in self._flatten_entries:      # cancelled before, still open
                left.append(f"the open {order.symbol} {order.side.value} order")
            self._flatten_entries.add(order.order_id)
            try:
                self._broker.cancel_order(order.order_id)
            except Exception as exc:
                logger.error(f"Could not cancel the {order.symbol} order: {exc}")
        if done:
            self._finish_flatten()
        elif left and (self._flatten_alerted is None
                       or now - self._flatten_alerted >= _REMIND_SECONDS):
            self._flatten_alerted = now
            self._activity.record(
                "kill", f"Kill switch could not close {', '.join(left)}"
                        f"{f' ({failure[:200]})' if failure else ''}. "
                        "It keeps trying while the engine runs. "
                        "To be sure, close it at the broker", level="critical")

    def _finish_flatten(self) -> None:
        killed, self._flatten = self._flatten == "kill", None
        self._unclosed.clear()
        self._close_failed.clear()
        if self._flatten_alerted is not None:
            self._flatten_alerted = None
            self._activity.record("kill", "Kill switch finished: every position is now closed",
                                  level="warning")
        if killed:
            self._save_state()

    @property
    def flattening(self) -> bool:
        """An emergency stop has not yet closed everything."""
        return self._flatten is not None

    def retry_closes(self) -> None:
        """
        Try again to close what an emergency stop, a stop-loss or a close signal
        could not. The run loop calls this on every turn; with nothing
        outstanding it makes no broker calls.
        """
        if self._flatten is None and not self._unclosed:
            return
        self.settle_unknown()
        with self._close_lock:
            if self._flatten is None:
                for symbol, (reason, protective) in list(self._unclosed.items()):
                    if self._paused and not protective:     # paused: signals place no orders
                        del self._unclosed[symbol]
                    else:
                        self._close_position(symbol, reason, protective)
                return
            failure = ""
            try:
                held = [p.symbol for p in self._broker.get_positions()]
            except Exception as exc:
                held, failure = [], str(exc)
            for symbol in held:
                if self._close_in_flight(symbol):
                    continue
                try:
                    order = self._broker.close_position(symbol, notes="close_all")
                    if order is not None:
                        order.expected_price = self._recent_mark(symbol)
                        self._bus.publish(OrderEvent(order=order, action="created"))
                except Exception as exc:
                    failure = str(exc)
                    logger.error(f"Emergency stop could not close {symbol} yet: {exc}")
            self._report_still_open(failure)

    # ── Pause / resume ────────────────────────────────────────

    def pause(self, reason: str = "manual") -> None:
        """
        Stop placing new orders. Signals are still generated and published,
        open positions are NOT closed (use emergency_stop for that).
        """
        with self._lock:
            if not self._paused:
                self._paused_at = datetime.now(UTC)
            self._paused       = True
            self._pause_reason = reason
        logger.warning(f"Engine PAUSED: {reason}")
        self._save_state()
        self._activity.record("pause", f"Trading paused: {reason}", level="warning")

    def resume(self) -> str | None:
        """
        Allow order placement again after pause(), a circuit-breaker trip or
        a kill. Re-bases the breaker at current equity: losses so far are
        accepted and the limits protect against further losses from here. The
        risk manager's drawdown peak is re-based only if its stop was reached,
        and never past the floor: 20% below the account's highest equity, new
        entries stay blocked whatever is pressed. The daily (2%) and weekly (5%) entry limits are not cleared; they lift
        at the next day / week.

        Returns a note for the audit trail if the drawdown stop was re-based or
        the floor still blocks new entries.
        """
        equity = None
        note = None
        try:
            equity = self._broker.get_account().equity
        except Exception as exc:
            logger.warning(f"Resume: could not read equity to re-base breaker: {exc}")
        self._breaker.reset(equity)
        if equity is not None:
            # Otherwise the risk manager's own drawdown stop would halt again on
            # the next signal, and with no positions equity could never recover.
            old_peak = self._portfolio.accept_drawdown(equity, self._risk.max_drawdown_pct)
            if old_peak is not None:
                note = (f"drawdown stop re-based at ${equity:,.2f} on resume "
                        f"(old peak ${old_peak:,.2f})")
        self._risk.clear_emergency_stop()
        with self._close_lock:
            if self._flatten is not None:
                self._flatten = self._flatten_alerted = None
                logger.warning("Resumed before the kill switch had closed everything: "
                               "what is still held is kept")
        below = self._portfolio.drawdown_from_high(equity or 0.0)
        if reached(below, MAX_DRAWDOWN_FROM_HIGH):
            note = (f"new trades stay blocked: the account is {below:.1%} below its high, "
                    f"past the {MAX_DRAWDOWN_FROM_HIGH:.0%} floor")
            self._risk.emergency_stop(note)
        if self._reconciler is not None:
            self._reconciler.accept_current()
        with self._lock:
            self._paused       = False
            self._pause_reason = None
            self._paused_at    = None
        logger.warning("Engine RESUMED")
        self._save_state()
        self._save_baselines()
        self._activity.record("resume", "Trading resumed" + (f"; {note}" if note else ""),
                              level="critical" if below >= MAX_DRAWDOWN_FROM_HIGH else "info")
        return note

    @property
    def is_paused(self) -> bool:
        return self._paused

    @property
    def pause_reason(self) -> str | None:
        return self._pause_reason

    @property
    def paused_at(self) -> datetime | None:
        return self._paused_at

    @property
    def broker(self) -> AbstractBroker:
        return self._broker

    @property
    def paper_mode(self) -> bool:
        return self._config.paper_mode

    @property
    def symbols(self) -> list[str]:
        return list(self._generators.keys())

    @property
    def risk_halted(self) -> bool:
        return self._risk.is_halted

    def record_cash_flow(self, amount: float, note: str = "") -> None:
        """
        A deposit (+) or withdrawal (−) settled. Shift every P&L baseline by
        the same amount so it isn't counted as profit or as a loss (and can't
        trip the circuit breaker).
        """
        self._breaker.record_flow(amount)
        self._portfolio.record_flow(amount)
        self._save_baselines()
        kind = "deposit" if amount > 0 else "withdrawal"
        self._activity.record("funding", f"{kind.capitalize()} of {abs(amount):,.2f} settled"
                              + (f" ({note})" if note else ""), amount=amount)

    def record_income(self, amount: float) -> None:
        """
        Interest was credited. Loss limits stay measured on trading results, so
        it can never make up for a loss. A cost (negative) is left to count.
        """
        if amount <= 0:
            return
        self._breaker.record_flow(amount)
        self._portfolio.record_flow(amount)
        self._save_baselines()

    def restore_income(self, interest: float) -> None:
        """
        After a restart: keep interest already in the account out of
        ``total_pnl``. The loss-limit marks were saved with it applied, so only
        the starting capital moves.
        """
        self._portfolio.initial_capital += max(interest, 0.0)

    # ── persisted control state + liveness ───────────────────

    def attach_state_store(self, store: Any) -> None:
        """
        Persist pause/kill across restarts. If the last run ended paused or
        killed, start paused (and halted) again: trading only resumes when
        someone explicitly resumes it. The daily / weekly loss count also
        continues where the last run left it. Raises if any of it can't be
        read: starting without it would forget a pause, a kill or the losses.
        """
        self._state_store = store
        baselines = store.load_baselines()
        if baselines:
            self._portfolio.restore(baselines)
        marks = store.load_marks()
        if marks:
            self._portfolio.restore_marks(marks)
        saved = store.load()
        if saved and (saved.get("reason") or "").endswith(_KILL_UNFINISHED):
            saved = {**saved, "halted": True,
                     "reason": saved["reason"].removesuffix(_KILL_UNFINISHED)}
            self._flatten = "kill"
            logger.critical("The last kill had not closed everything: carrying on with it")
        if saved and saved.get("halted"):
            self._risk.emergency_stop(saved.get("reason") or "kill switch (before restart)")
        if saved and (saved.get("paused") or saved.get("halted")):
            reason = saved.get("reason") or "paused"
            while reason.startswith(_RESTART_PREFIX):  # older builds saved it wrapped
                reason = reason[len(_RESTART_PREFIX):]
            self.pause(reason)
            # Show the restart on screen, but save the original reason so it
            # doesn't grow another prefix on every restart.
            self._pause_reason = _RESTART_PREFIX + reason

    def _save_state(self) -> None:
        if self._state_store is None:
            return
        try:
            reason = self._pause_reason
            if reason and reason.startswith(_RESTART_PREFIX):
                reason = reason[len(_RESTART_PREFIX):]
            if self._flatten == "kill":
                reason = f"{reason or 'kill switch'}{_KILL_UNFINISHED}"
            self._state_store.save(self._paused, self._risk.is_halted, reason)
        except Exception as exc:
            logger.error(f"Could not save engine state: {exc}")

    def _save_baselines(self) -> None:
        """Save the loss-limit baselines and drawdown marks if changed. Never raises."""
        marks = self._portfolio.marks()
        if self._state_store is not None and marks is not None and marks != self._saved_marks:
            try:
                self._state_store.save_marks(marks)
                self._saved_marks = marks
            except Exception as exc:
                logger.error(f"Could not save the drawdown high: {exc}")
        current = self._portfolio.baselines()
        if self._state_store is None or current is None or current == self._saved_baselines:
            return
        try:
            self._state_store.save_baselines(current)
            self._saved_baselines = current
        except Exception as exc:
            logger.error(f"Could not save the daily/weekly loss count: {exc}")

    def heartbeat(self, max_age_seconds: float | None = None) -> None:
        """Called by the run loop every cycle; /healthz fails if it goes stale."""
        self._heartbeat_at = time.monotonic()
        if max_age_seconds is not None:
            self._heartbeat_max_age = max_age_seconds

    database_problem: str | None = None
    """Why the trading database can't be used now (``/healthz`` fails), or None."""
    stops_watched: bool = True
    """False once this engine may no longer sell between bars (its lease is gone)."""

    def is_alive(self) -> bool:
        if self._heartbeat_at is None or self._heartbeat_max_age is None:
            return True  # no loop supervising (tests, API-only)
        return time.monotonic() - self._heartbeat_at <= self._heartbeat_max_age

    def attach_reconciler(self, reconciler: Reconciler) -> None:
        self._reconciler = reconciler

    def reconcile(self) -> None:
        """Compare our records with the broker; pauses on a confirmed mismatch."""
        if self._reconciler is not None:
            self._reconciler.check()

    def reconciliation_state(self) -> dict[str, Any] | None:
        return None if self._reconciler is None else self._reconciler.state()

    @property
    def activity(self) -> ActivityLog:
        return self._activity

    @property
    def limits(self) -> TradingLimits:
        return self._limits

    def set_limits(self, limits: TradingLimits) -> None:
        """Swap in new effective limits (bounded phone controls); counters are kept."""
        self._limits = limits
        self._gate.limits = limits
        self._breaker.limits = limits

    @property
    def gate(self) -> PreTradeGate:
        return self._gate

    @property
    def breaker(self) -> CircuitBreaker:
        return self._breaker

    def portfolio_snapshot(self) -> PortfolioSnapshot:
        """Current account + positions snapshot with P&L and drawdown."""
        return self._portfolio.snapshot(self._broker)

    # ── Position management ───────────────────────────────────

    def _close_position(self, symbol: str, reason: str = "", protective: bool = True) -> bool:
        """
        Close an open position with a market order. True: the order is with the
        broker, or nothing is held. False: it failed; :meth:`retry_closes` tries
        again. ``protective`` closes (stops, targets) go on while paused.
        """
        with self._close_lock:
            if self._close_in_flight(symbol):
                logger.info(f"Not closing {symbol} again: a closing order is still open")
                self._unclosed.pop(symbol, None)
                return True
            try:
                order = self._broker.close_position(symbol, notes=reason)
            except Exception as exc:
                if not self._is_gone(symbol):
                    self._close_not_sent(symbol, reason, protective, exc)
                    return False
                logger.info(f"{symbol} is no longer held, so it was not sold again: {exc}")
                order = None
            self._unclosed.pop(symbol, None)
            self._close_failed.pop(symbol, None)
            if order is None:
                logger.info(f"Nothing to close for {symbol} ({reason})")
                return True
            order.expected_price = self._recent_mark(symbol)
            try:
                self._bus.publish(OrderEvent(order=order, action="created"))
            except Exception as exc:
                logger.error(f"Order event publish failed: {exc}")
            logger.info(f"Closing order sent for {symbol}: {reason}")
            return True

    def _is_gone(self, symbol: str) -> bool:
        """The broker says it is not held (its own stop may have just sold it)."""
        try:
            return self._broker.get_position(symbol) is None
        except Exception:
            return False

    def _close_not_sent(self, symbol: str, reason: str, protective: bool,
                        exc: Exception) -> None:
        logger.error(f"Failed to close {symbol}: {exc}")
        _, was_protective = self._unclosed.get(symbol, ("", False))
        self._unclosed[symbol] = (reason, protective or was_protective)
        now, told = time.monotonic(), self._close_failed.get(symbol)
        if told is None or now - told >= _REMIND_SECONDS:
            self._close_failed[symbol] = now
            self._activity.record(
                "error", f"Could not close {symbol}, it is still held. Trying again: "
                         f"{str(exc)[:200]}", level="critical", symbol=symbol)

    def _close_in_flight(self, symbol: str) -> bool:
        """An unfilled market order against the position (bracket legs aren't market)."""
        try:
            position = self._broker.get_position(symbol)
            if position is None:
                return False
            if position.last_price:
                self._close_marks[symbol] = (position.last_price, time.monotonic())
            return any(o.symbol == symbol and o.order_type == OrderType.MARKET
                       and o.side != position.side
                       for o in self._broker.get_open_orders(symbol))
        except Exception:
            return False                       # can't tell: protection comes first

    # ── Hard limits ───────────────────────────────────────────

    _breaker_reason: str | None = None

    def _check_breaker(self, snap: PortfolioSnapshot) -> bool:
        """Feed equity to the breaker; pause the engine if it trips. True = blocked."""
        reason = self._breaker.update(snap.equity)
        if reason:
            self._breaker_reason = reason
            logger.critical(f"CIRCUIT BREAKER TRIPPED: {reason}")
            self._activity.record("breaker", f"Circuit breaker tripped: {reason}",
                                  level="critical")
            self.pause(f"circuit breaker: {reason}")
        return self._breaker.tripped

    def _safe_price(self, symbol: str) -> float | None:
        try:
            return self._broker.get_latest_price(symbol)
        except Exception:
            return None

    # ── Rate limiting ─────────────────────────────────────────

    def _can_signal(self, symbol: str) -> bool:
        """Return False if we should throttle signals for this symbol."""
        # Check cooldown (bars since last signal)
        last = self._last_signal.get(symbol)
        if last is not None:
            elapsed = (self._now() - last).total_seconds()
            min_seconds = (self._config.min_bars_between_signals
                           * self._config.primary_timeframe.seconds)
            if elapsed < min_seconds:
                return False

        # Check daily signal limit
        self._roll_day()
        today_count = self._signal_count_today.get(symbol, 0)
        return today_count < self._config.max_signals_per_day

    def _roll_day(self) -> None:
        """Reset the per-symbol daily entry counts when the (UTC) date changes."""
        today = self._now().date()
        if self._count_day != today:
            self._count_day = today
            self._signal_count_today.clear()

    # ── Event handlers ────────────────────────────────────────

    def _on_fill(self, event: FillEvent) -> None:
        """Update risk manager state when a fill arrives."""
        fill = event.fill
        # In a full system, look up the corresponding trade's PnL
        # here we just log it
        logger.debug(f"Fill received: {fill.side.value} {fill.quantity} {fill.symbol} @ {fill.price}")

    # ── Status ────────────────────────────────────────────────

    def status(self) -> dict[str, Any]:
        """Return engine status dict for the dashboard / health check."""
        portfolio = self._portfolio.snapshot(self._broker)
        self._risk.update_pnl(portfolio)
        return {
            "running":         self._running,
            "paper_mode":      self._config.paper_mode,
            "symbols":         list(self._generators.keys()),
            "equity":          portfolio.equity,
            "open_positions":  portfolio.position_count,
            "daily_pnl":       portfolio.daily_pnl,
            "paused":          self._paused,
            "pause_reason":    self._pause_reason,
            "risk_halted":     self._risk.is_halted,
            "risk_status":     self._risk.status_report(),
            "circuit_breaker": self._breaker.state(),
            "gate_usage":      self._gate.usage(),
            "reconciliation":  self.reconciliation_state(),
        }
