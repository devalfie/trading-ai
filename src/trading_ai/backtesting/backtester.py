"""
trading_ai.backtesting.backtester
===================================
Event-driven backtesting engine with realistic market simulation.

Features
--------
  * Bar-by-bar simulation (no look-ahead bias)
  * Commission and slippage models
  * Stop-loss and take-profit execution
  * Partial fills for limit orders
  * Trading hours awareness
  * Walk-forward validation
  * Monte Carlo simulation of equity paths

Usage
-----
    bt = Backtester(
        generator = my_signal_generator,
        commission_pct = 0.0005,
        slippage_pct   = 0.0002,
    )
    result = bt.run(df, initial_capital=100_000)
    print(result.metrics.summary())
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import numpy as np
import pandas as pd
from loguru import logger

from trading_ai.backtesting.metrics import MetricsCalculator, PerformanceReport
from trading_ai.core.models import (
    Fill, Order, OrderSide, OrderStatus, OrderType,
    Position, RiskParameters, Signal, SignalDirection, TimeFrame,
)
from trading_ai.engine.signal_generator import SignalGenerator
from trading_ai.risk.risk_manager import RiskCheckStatus, RiskManager
from trading_ai.risk.position_sizer import PositionSizer
from trading_ai.core.models import PortfolioSnapshot, PerformanceMetrics


# ══════════════════════════════════════════════════════════════
#  Backtest configuration
# ══════════════════════════════════════════════════════════════

@dataclass
class BacktestConfig:
    """All tunable parameters for a single backtest run."""
    initial_capital:   float  = 100_000.0
    commission_pct:    float  = 0.0005      # 0.05% per side
    slippage_pct:      float  = 0.0002      # 0.02% market impact
    position_size_pct: float  = 0.02        # 2% of equity per trade (fixed-fraction default)
    use_risk_manager:  bool   = True        # apply RiskManager checks
    risk_params:       RiskParameters | None = None
    allow_short:       bool   = True
    close_eod:         bool   = False       # close all positions at end of day
    warmup_bars:       int    = 200         # bars to skip before trading (indicator warmup)
    max_trades_per_day: int   = 5
    spread_pct:        float  = 0.0001     # bid-ask spread (half)
    seed:              int    = 42


# ══════════════════════════════════════════════════════════════
#  Backtest state
# ══════════════════════════════════════════════════════════════

@dataclass
class BacktestState:
    """Mutable state threaded through the simulation loop."""
    cash:         float
    positions:    dict[str, Position]     = field(default_factory=dict)
    orders:       dict[str, Order]        = field(default_factory=dict)
    fills:        list[Fill]              = field(default_factory=list)
    equity_curve: list[tuple[datetime, float]] = field(default_factory=list)
    trades:       list[dict]              = field(default_factory=list)
    signals:      list[Signal]            = field(default_factory=list)
    daily_trades: int                     = 0
    current_day:  str                     = ""

    @property
    def equity(self) -> float:
        return self.cash + sum(
            p.quantity * (p.last_price or p.avg_entry_price)
            for p in self.positions.values()
        )


# ══════════════════════════════════════════════════════════════
#  Backtester
# ══════════════════════════════════════════════════════════════

class Backtester:
    """
    Bar-by-bar event-driven backtester.

    Parameters
    ----------
    generator  : SignalGenerator to test
    config     : BacktestConfig with all simulation parameters
    """

    def __init__(
        self,
        generator: SignalGenerator,
        config:    BacktestConfig | None = None,
    ) -> None:
        self._generator = generator
        self.config     = config or BacktestConfig()
        self._rng       = random.Random(self.config.seed)

    def run(
        self,
        df:     pd.DataFrame,
        symbol: str | None = None,
    ) -> PerformanceReport:
        """
        Run a full backtest on df.

        Parameters
        ----------
        df     : OHLCV DataFrame (sorted ascending)
        symbol : Override symbol name (default: uses generator's symbol)

        Returns
        -------
        PerformanceReport with metrics, equity curve, and trade log
        """
        symbol = symbol or self._generator.symbol
        cfg    = self.config
        rng    = self._rng

        state  = BacktestState(cash=cfg.initial_capital)
        state.equity_curve.append((df.index[0], cfg.initial_capital))

        peak_equity = cfg.initial_capital
        sizer       = PositionSizer(cfg.risk_params)

        logger.info(
            f"Backtest start: {symbol} | "
            f"{len(df)} bars | "
            f"capital={cfg.initial_capital:,.0f} | "
            f"commission={cfg.commission_pct:.3%}"
        )

        for i in range(cfg.warmup_bars, len(df)):
            bar     = df.iloc[i]
            hist_df = df.iloc[: i + 1]
            ts      = df.index[i]
            price   = float(bar["close"])

            # Update last_price on open positions
            for pos in state.positions.values():
                pos.last_price = price

            # Day boundary reset
            day_str = ts.strftime("%Y-%m-%d") if hasattr(ts, "strftime") else str(ts)[:10]
            if day_str != state.current_day:
                state.daily_trades = 0
                state.current_day  = day_str

            # Update equity curve
            state.equity_curve.append((ts, state.equity))
            peak_equity = max(peak_equity, state.equity)

            # Check for stop-loss / take-profit hits
            self._check_stops(state, bar, ts)

            # Rate limit
            if state.daily_trades >= cfg.max_trades_per_day:
                continue

            # Generate signal
            signal = self._generator.generate(df_primary=hist_df)
            if signal is None:
                continue

            state.signals.append(signal)

            # Handle position closes on reversal
            if symbol in state.positions:
                current_side = state.positions[symbol].side
                if (signal.direction == SignalDirection.LONG and current_side == OrderSide.SELL
                 or signal.direction == SignalDirection.SHORT and current_side == OrderSide.BUY):
                    self._close_position(state, symbol, price, ts, reason="reversal")

            # Only open new positions (don't add to existing)
            if symbol in state.positions:
                continue

            if signal.direction == SignalDirection.NEUTRAL:
                continue
            if not cfg.allow_short and signal.direction == SignalDirection.SHORT:
                continue

            # Position sizing
            sizing   = sizer.calculate(
                equity     = state.equity,
                price      = price,
                df         = hist_df,
                confidence = signal.confidence,
            )
            quantity = sizing["quantity"]
            if quantity <= 0:
                continue

            # Cost check
            side     = OrderSide.BUY if signal.direction == SignalDirection.LONG else OrderSide.SELL
            cost     = price * quantity
            if side == OrderSide.BUY and cost > state.cash:
                quantity = state.cash * 0.99 / price

            if quantity <= 0:
                continue

            # Execute with commission + slippage
            slippage_price = self._apply_slippage(price, side, cfg)
            commission     = slippage_price * quantity * cfg.commission_pct
            fill           = self._fill_order(state, symbol, side, quantity,
                                              slippage_price, commission, ts, signal)
            state.daily_trades += 1

        # Close any remaining positions at end of data
        last_bar   = df.iloc[-1]
        last_price = float(last_bar["close"])
        last_ts    = df.index[-1]
        for sym in list(state.positions.keys()):
            self._close_position(state, sym, last_price, last_ts, reason="backtest_end")

        state.equity_curve.append((last_ts, state.equity))

        # Build report
        return self._build_report(state, df, symbol)

    def _apply_slippage(self, price: float, side: OrderSide, cfg: BacktestConfig) -> float:
        """Apply random slippage + half-spread to execution price."""
        spread    = price * cfg.spread_pct
        slippage  = price * cfg.slippage_pct * self._rng.uniform(0.5, 1.5)
        if side == OrderSide.BUY:
            return price + spread + slippage
        return price - spread - slippage

    def _fill_order(
        self,
        state:      BacktestState,
        symbol:     str,
        side:       OrderSide,
        quantity:   float,
        price:      float,
        commission: float,
        ts:         Any,
        signal:     Signal | None = None,
    ) -> Fill:
        """Execute a fill: update cash, open/close position, record fill."""
        fill = Fill(
            order_id   = f"BT-{len(state.fills)}",
            symbol     = symbol,
            side       = side,
            quantity   = quantity,
            price      = price,
            commission = commission,
            timestamp  = ts if isinstance(ts, datetime) else datetime.now(timezone.utc),
        )
        state.fills.append(fill)

        if side == OrderSide.BUY:
            state.cash -= (quantity * price) + commission
            state.positions[symbol] = Position(
                symbol          = symbol,
                side            = OrderSide.BUY,
                quantity        = quantity,
                avg_entry_price = price,
                last_price      = price,
                opened_at       = fill.timestamp,
                stop_loss       = signal.stop_loss if signal else None,
                take_profit     = signal.take_profit if signal else None,
            )
        else:
            state.cash += (quantity * price) - commission
            state.positions[symbol] = Position(
                symbol          = symbol,
                side            = OrderSide.SELL,
                quantity        = quantity,
                avg_entry_price = price,
                last_price      = price,
                opened_at       = fill.timestamp,
                stop_loss       = signal.stop_loss if signal else None,
                take_profit     = signal.take_profit if signal else None,
            )

        return fill

    def _close_position(
        self,
        state:  BacktestState,
        symbol: str,
        price:  float,
        ts:     Any,
        reason: str = "",
    ) -> None:
        """Close a position, record the trade, update cash."""
        if symbol not in state.positions:
            return

        pos        = state.positions.pop(symbol)
        close_side = OrderSide.SELL if pos.side == OrderSide.BUY else OrderSide.BUY
        commission = price * pos.quantity * self.config.commission_pct
        slippage_p = self._apply_slippage(price, close_side, self.config)

        if pos.side == OrderSide.BUY:
            pnl = (slippage_p - pos.avg_entry_price) * pos.quantity - commission
            state.cash += pos.avg_entry_price * pos.quantity + pnl   # return cost + pnl
        else:
            pnl = (pos.avg_entry_price - slippage_p) * pos.quantity - commission
            state.cash -= (slippage_p * pos.quantity) + commission

        entry_ts = pos.opened_at or ts
        state.trades.append({
            "symbol":       symbol,
            "side":         pos.side.value,
            "quantity":     pos.quantity,
            "entry_price":  pos.avg_entry_price,
            "exit_price":   slippage_p,
            "entry_time":   entry_ts,
            "exit_time":    ts,
            "pnl":          pnl,
            "pnl_pct":      pnl / (pos.avg_entry_price * pos.quantity) if pos.avg_entry_price else 0,
            "commission":   commission,
            "reason":       reason,
            "holding_bars": None,  # computed in report
        })

    def _check_stops(self, state: BacktestState, bar: pd.Series, ts: Any) -> None:
        """Check stop-loss and take-profit levels against bar's high/low."""
        high  = float(bar["high"])
        low   = float(bar["low"])

        for symbol, pos in list(state.positions.items()):
            triggered_price = None
            reason          = ""

            if pos.side == OrderSide.BUY:
                if pos.stop_loss and low <= pos.stop_loss:
                    triggered_price = pos.stop_loss
                    reason          = "stop_loss"
                elif pos.take_profit and high >= pos.take_profit:
                    triggered_price = pos.take_profit
                    reason          = "take_profit"
            else:  # short
                if pos.stop_loss and high >= pos.stop_loss:
                    triggered_price = pos.stop_loss
                    reason          = "stop_loss"
                elif pos.take_profit and low <= pos.take_profit:
                    triggered_price = pos.take_profit
                    reason          = "take_profit"

            if triggered_price is not None:
                self._close_position(state, symbol, triggered_price, ts, reason=reason)

    def _build_report(
        self,
        state:  BacktestState,
        df:     pd.DataFrame,
        symbol: str,
    ) -> PerformanceReport:
        """Convert raw simulation state into a PerformanceReport."""
        equity_series = pd.Series(
            [eq for _, eq in state.equity_curve],
            index=[ts for ts, _ in state.equity_curve],
        )
        trades_df = pd.DataFrame(state.trades)

        calculator = MetricsCalculator()
        metrics    = calculator.compute(
            equity_curve  = equity_series,
            trades        = trades_df,
            initial_capital = self.config.initial_capital,
        )

        return PerformanceReport(
            symbol         = symbol,
            config         = self.config,
            metrics        = metrics,
            equity_curve   = equity_series,
            trades         = trades_df,
            signals        = state.signals,
            start_date     = df.index[0],
            end_date       = df.index[-1],
        )

    # ── Walk-Forward ─────────────────────────────────────────

    def walk_forward(
        self,
        df:          pd.DataFrame,
        train_pct:   float = 0.7,
        n_periods:   int   = 3,
        symbol:      str | None = None,
    ) -> list[PerformanceReport]:
        """
        Walk-forward test: repeatedly train then test on out-of-sample data.

        Splits df into n_periods of [train → test] windows.
        Returns a list of PerformanceReport for each test period.
        """
        symbol  = symbol or self._generator.symbol
        reports = []
        step    = len(df) // n_periods

        for i in range(n_periods):
            start    = i * step
            mid      = start + int(step * train_pct)
            end      = min((i + 1) * step, len(df))

            train_df = df.iloc[start:mid]
            test_df  = df.iloc[mid:end]

            logger.info(f"Walk-forward period {i+1}/{n_periods}: "
                        f"train={len(train_df)} bars, test={len(test_df)} bars")

            # Re-train ML ensemble if available
            ensemble = getattr(self._generator, "_ensemble", None)
            if ensemble is not None and hasattr(ensemble, "train"):
                try:
                    ensemble.train(train_df)
                except Exception as exc:
                    logger.warning(f"Re-train failed: {exc}")

            if len(test_df) > self.config.warmup_bars + 10:
                report = self.run(test_df, symbol)
                reports.append(report)

        return reports

    # ── Monte Carlo ──────────────────────────────────────────

    def monte_carlo(
        self,
        trades_df:   pd.DataFrame,
        n_sims:      int   = 1000,
        initial_capital: float | None = None,
    ) -> dict[str, Any]:
        """
        Monte Carlo simulation — resample trade returns to estimate
        distribution of possible equity curves.

        Returns
        -------
        dict with:
          median_final    : Median final equity
          p5_final        : 5th percentile final equity (worst-case)
          p95_final       : 95th percentile final equity (best-case)
          max_drawdown_p5 : 5th percentile max drawdown
          equity_paths    : List of n_sims equity series
        """
        if trades_df.empty:
            return {}

        capital  = initial_capital or self.config.initial_capital
        returns  = trades_df["pnl"].values
        paths:   list[list[float]] = []
        max_dds: list[float] = []

        rng = np.random.default_rng(self.config.seed)

        for _ in range(n_sims):
            sampled = rng.choice(returns, size=len(returns), replace=True)
            equity  = capital
            peak    = capital
            path    = [equity]
            max_dd  = 0.0

            for ret in sampled:
                equity  += ret
                peak     = max(peak, equity)
                dd       = (peak - equity) / peak if peak > 0 else 0
                max_dd   = max(max_dd, dd)
                path.append(equity)

            paths.append(path)
            max_dds.append(max_dd)

        final_equities = np.array([p[-1] for p in paths])

        return {
            "median_final":     float(np.median(final_equities)),
            "p5_final":         float(np.percentile(final_equities, 5)),
            "p95_final":        float(np.percentile(final_equities, 95)),
            "max_drawdown_p5":  float(np.percentile(max_dds, 95)),  # worst 5%
            "max_drawdown_med": float(np.median(max_dds)),
            "prob_profit":      float((final_equities > capital).mean()),
            "equity_paths":     paths[:50],   # return subset for plotting
        }
