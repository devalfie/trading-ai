"""
trading_ai.backtesting.backtester
===================================
Event-driven backtesting engine with realistic market simulation.

Features
--------
  * Bar-by-bar simulation with no look-ahead: a signal computed on bar t's
    close is filled at bar t+1's open (``fill_mode="next_open"``)
  * Commission, spread and slippage models
  * Gap-aware stop-loss / take-profit (a gap through the stop fills at the open)
  * Correct long *and* short mark-to-market accounting
  * Buy-and-hold benchmark, exposure and holding-period stats
  * Walk-forward validation (each test window keeps its preceding history
    as indicator warm-up, and ML is only ever trained on earlier data)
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
from datetime import UTC, datetime
from typing import Any

import numpy as np
import pandas as pd
from loguru import logger

from trading_ai.backtesting.metrics import MetricsCalculator, PerformanceReport
from trading_ai.core.models import (
    Fill,
    Order,
    OrderSide,
    Position,
    RiskParameters,
    Signal,
    SignalDirection,
)
from trading_ai.engine.signal_generator import SignalGenerator
from trading_ai.risk.position_sizer import PositionSizer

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
    fill_mode:         str    = "next_open"  # "next_open" (realistic) | "close" (legacy, optimistic)
    lookback_window:   int    = 500         # bars of history handed to the generator (0 = all)
    # Position sizing: "risk" = PositionSizer (ATR risk, capped by
    # RiskParameters.max_position_size_pct); "vol_target" = size each position
    # so its expected annualised volatility ≈ target_vol × confidence.
    sizing_mode:       str    = "risk"
    target_vol:        float  = 0.15        # annualised, for sizing_mode="vol_target"
    max_gross_leverage: float = 1.0         # cap on position notional / equity
    confidence_floor:  float  = 0.5         # vol_target: size multiplier at zero confidence
    vol_lookback:      int    = 20          # bars of returns used to estimate volatility
    periods_per_year:  int    = 252
    # Exits (mirror engine/exits.py so backtests match live behaviour)
    trailing_stop_pct: float | None = None  # stop follows best price since entry, never loosens
    max_holding_bars:  int | None   = None  # time stop: exit at the open after N bars
    # "live" = replay through the production engine (trading_ai.sim): risk
    # manager, pre-trade gate, cooldown, daily cap and exits exactly as live.
    # "legacy" = this module's own simplified simulator.
    engine:            str          = "live"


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
        """Cash plus signed market value (shorts are a liability)."""
        total = self.cash
        for p in self.positions.values():
            mv = p.quantity * (p.last_price or p.avg_entry_price)
            total += mv if p.side == OrderSide.BUY else -mv
        return total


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
        self._entry_bars: dict[str, int | None] = {}
        self._best_price: dict[str, float] = {}

    def run(
        self,
        df:          pd.DataFrame,
        symbol:      str | None = None,
        trade_start: int | None = None,
    ) -> PerformanceReport:
        """
        Run a full backtest on df.

        Parameters
        ----------
        df          : OHLCV DataFrame (sorted ascending)
        symbol      : Override symbol name (default: uses generator's symbol)
        trade_start : First bar index on which trading may happen. Earlier
                      bars are only used as indicator history. Defaults to
                      ``config.warmup_bars``. Use it to keep ML training
                      data out of the scored period.

        Returns
        -------
        PerformanceReport with metrics, equity curve, trade log and benchmark
        """
        symbol = symbol or self._generator.symbol
        cfg    = self.config
        if cfg.engine == "live":
            from trading_ai.sim.backtest import live_backtest
            return live_backtest(self._generator, df, symbol, cfg, trade_start)
        start  = max(cfg.warmup_bars, trade_start or 0)
        if start >= len(df) - 1:
            raise ValueError(
                f"Not enough bars to backtest: have {len(df)}, trading starts at bar {start}"
            )

        opens  = df["open"].to_numpy(dtype=float)
        highs  = df["high"].to_numpy(dtype=float)
        lows   = df["low"].to_numpy(dtype=float)
        closes = df["close"].to_numpy(dtype=float)
        index  = df.index

        state  = BacktestState(cash=cfg.initial_capital)
        state.equity_curve.append((index[start - 1], cfg.initial_capital))
        sizer  = PositionSizer(cfg.risk_params)
        pending: Signal | None = None
        bars_in_market = 0

        logger.info(
            f"Backtest start: {symbol} | {len(df) - start} trading bars "
            f"(+{start} warm-up) | capital={cfg.initial_capital:,.0f} | "
            f"commission={cfg.commission_pct:.3%} | fill={cfg.fill_mode}"
        )

        for i in range(start, len(df)):
            ts = index[i]

            day_str = ts.strftime("%Y-%m-%d") if hasattr(ts, "strftime") else str(ts)[:10]
            if day_str != state.current_day:
                state.daily_trades = 0
                state.current_day  = day_str

            # 1. Execute yesterday's decision at today's open
            if pending is not None:
                self._execute_signal(state, symbol, pending, opens[i], ts, i, sizer, df.iloc[: i])
                pending = None

            # 2. Intrabar stop / target (gap-aware)
            self._check_stops(state, opens[i], highs[i], lows[i], ts, i)

            # 3. Mark to market at the close
            for pos in state.positions.values():
                pos.last_price = closes[i]
            if state.positions:
                bars_in_market += 1
            state.equity_curve.append((ts, state.equity))

            if i == len(df) - 1 or state.daily_trades >= cfg.max_trades_per_day:
                continue

            # 4. Decide on information up to and including this bar's close
            lo = 0 if cfg.lookback_window <= 0 else max(0, i + 1 - cfg.lookback_window)
            signal = self._generator.generate(df_primary=df.iloc[lo: i + 1])
            if signal is None:
                continue
            state.signals.append(signal)

            if cfg.fill_mode == "close":
                self._execute_signal(state, symbol, signal, closes[i], ts, i, sizer, df.iloc[: i + 1])
                state.equity_curve[-1] = (ts, state.equity)
            else:
                pending = signal

        # Close any remaining positions at the final close
        last_ts = index[-1]
        for sym in list(state.positions.keys()):
            self._close_position(state, sym, closes[-1], last_ts, reason="backtest_end", bar=len(df) - 1)
        state.equity_curve[-1] = (last_ts, state.equity)

        report = self._build_report(state, df.iloc[start - 1:], symbol)
        report.exposure = bars_in_market / max(1, len(df) - start)
        return report

    def _execute_signal(
        self,
        state:  BacktestState,
        symbol: str,
        signal: Signal,
        price:  float,
        ts:     Any,
        bar:    int,
        sizer:  PositionSizer,
        hist:   pd.DataFrame,
    ) -> None:
        """Turn a signal into position changes at ``price``."""
        cfg = self.config
        pos = state.positions.get(symbol)

        if pos is not None:
            reverse = (
                (signal.direction == SignalDirection.LONG and pos.side == OrderSide.SELL)
                or (signal.direction == SignalDirection.SHORT and pos.side == OrderSide.BUY)
                or signal.direction == SignalDirection.CLOSE
            )
            if not reverse:
                return  # already positioned in this direction; don't pyramid
            self._close_position(state, symbol, price, ts, reason="reversal", bar=bar)

        if signal.direction not in (SignalDirection.LONG, SignalDirection.SHORT):
            return
        if not cfg.allow_short and signal.direction == SignalDirection.SHORT:
            return

        equity = state.equity
        if cfg.sizing_mode == "vol_target":
            quantity = self._vol_target_quantity(equity, price, hist, signal.confidence)
        else:
            sizing = sizer.calculate(
                equity     = equity,
                price      = price,
                df         = hist.tail(100),
                confidence = signal.confidence,
            )
            quantity = sizing["quantity"]
        side     = OrderSide.BUY if signal.direction == SignalDirection.LONG else OrderSide.SELL
        fill_px  = self._apply_slippage(price, side, cfg)

        # Never use more than available cash (long) or equity (short notional)
        budget = state.cash if side == OrderSide.BUY else max(0.0, equity)
        max_qty = budget * 0.99 / (fill_px * (1 + cfg.commission_pct))
        quantity = min(quantity, max_qty)
        if quantity <= 0:
            return

        # Signal stops were set relative to the signal bar's close — re-anchor
        # the same distances to the actual fill price.
        stop, target = signal.stop_loss, signal.take_profit
        ref = signal.entry_price
        if ref:
            if stop is not None:
                stop = fill_px - (ref - stop)
            if target is not None:
                target = fill_px + (target - ref)

        commission = fill_px * quantity * cfg.commission_pct
        self._fill_order(state, symbol, side, quantity, fill_px, commission, ts,
                         signal, stop=stop, target=target, bar=bar)
        state.daily_trades += 1

    def _vol_target_quantity(
        self, equity: float, price: float, hist: pd.DataFrame, confidence: float
    ) -> float:
        """
        Volatility targeting: notional = equity × target_vol / realised_vol,
        scaled by signal confidence and capped by ``max_gross_leverage``.
        Calm markets get bigger positions, turbulent ones smaller, so every
        trade carries roughly the same risk.
        """
        cfg = self.config
        rets = hist["close"].pct_change().dropna().tail(cfg.vol_lookback)
        if len(rets) < max(5, cfg.vol_lookback // 2) or price <= 0:
            return 0.0
        realised = float(rets.std()) * np.sqrt(cfg.periods_per_year)
        if not np.isfinite(realised) or realised <= 0:
            return 0.0
        conf = max(0.0, min(1.0, confidence))
        # A signal that cleared the threshold always gets at least half size.
        scale = cfg.confidence_floor + (1 - cfg.confidence_floor) * conf
        weight = min(cfg.max_gross_leverage, cfg.target_vol / realised * scale)
        return equity * weight / price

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
        stop:       float | None = None,
        target:     float | None = None,
        bar:        int | None = None,
    ) -> Fill:
        """Execute a fill: update cash, open/close position, record fill."""
        fill = Fill(
            order_id   = f"BT-{len(state.fills)}",
            symbol     = symbol,
            side       = side,
            quantity   = quantity,
            price      = price,
            commission = commission,
            timestamp  = ts if isinstance(ts, datetime) else datetime.now(UTC),
        )
        state.fills.append(fill)
        if stop is None and signal is not None:
            stop = signal.stop_loss
        if target is None and signal is not None:
            target = signal.take_profit
        self._entry_bars[symbol] = bar

        if side == OrderSide.BUY:
            state.cash -= (quantity * price) + commission
            state.positions[symbol] = Position(
                symbol          = symbol,
                side            = OrderSide.BUY,
                quantity        = quantity,
                avg_entry_price = price,
                last_price      = price,
                opened_at       = fill.timestamp,
                stop_loss       = stop,
                take_profit     = target,
                signal_id       = signal.signal_id if signal else None,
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
                stop_loss       = stop,
                take_profit     = target,
                signal_id       = signal.signal_id if signal else None,
            )

        return fill

    def _close_position(
        self,
        state:  BacktestState,
        symbol: str,
        price:  float,
        ts:     Any,
        reason: str = "",
        bar:    int | None = None,
        apply_slippage: bool = True,
    ) -> None:
        """Close a position, record the trade, update cash."""
        if symbol not in state.positions:
            return

        pos        = state.positions.pop(symbol)
        close_side = OrderSide.SELL if pos.side == OrderSide.BUY else OrderSide.BUY
        exit_px    = self._apply_slippage(price, close_side, self.config) if apply_slippage else price
        commission = exit_px * pos.quantity * self.config.commission_pct

        if pos.side == OrderSide.BUY:
            state.cash += exit_px * pos.quantity - commission
            pnl = (exit_px - pos.avg_entry_price) * pos.quantity - commission
        else:
            state.cash -= exit_px * pos.quantity + commission
            pnl = (pos.avg_entry_price - exit_px) * pos.quantity - commission

        entry_bar = self._entry_bars.pop(symbol, None)
        self._best_price.pop(symbol, None)
        state.trades.append({
            "symbol":       symbol,
            "side":         pos.side.value,
            "quantity":     pos.quantity,
            "entry_price":  pos.avg_entry_price,
            "exit_price":   exit_px,
            "entry_time":   pos.opened_at or ts,
            "exit_time":    ts,
            "pnl":          pnl,
            "pnl_pct":      pnl / (pos.avg_entry_price * pos.quantity) if pos.avg_entry_price else 0,
            "commission":   commission,
            "reason":       reason,
            "holding_bars": (bar - entry_bar) if (bar is not None and entry_bar is not None) else None,
        })

    def _check_stops(
        self,
        state: BacktestState,
        open_: float,
        high:  float,
        low:   float,
        ts:    Any,
        bar:   int | None = None,
    ) -> None:
        """
        Check stop-loss / take-profit against the bar's range.

        * If the bar *opens* beyond a level (gap), fill at the open — you
          cannot get your stop price when the market gaps through it.
        * If both stop and target are inside the bar's range we assume the
          stop hit first (conservative: OHLC bars don't tell us the order).
        """
        cfg = self.config
        for symbol, pos in list(state.positions.items()):
            sl, tp = pos.stop_loss, pos.take_profit
            px, reason = None, ""
            is_long = pos.side == OrderSide.BUY

            # Time stop: leave at the open once the holding period is used up
            entry_bar = self._entry_bars.get(symbol)
            if (cfg.max_holding_bars and bar is not None and entry_bar is not None
                    and bar - entry_bar >= cfg.max_holding_bars):
                self._close_position(state, symbol, open_, ts, reason="time_stop", bar=bar)
                continue

            # Trailing stop from the best price seen on *previous* bars
            if cfg.trailing_stop_pct:
                best = self._best_price.get(symbol, pos.avg_entry_price)
                trail = best * (1 - cfg.trailing_stop_pct) if is_long else best * (1 + cfg.trailing_stop_pct)
                if sl is None or (is_long and trail > sl) or (not is_long and trail < sl):
                    sl = trail

            if pos.side == OrderSide.BUY:
                if sl is not None and open_ <= sl:
                    px, reason = open_, "stop_loss_gap"
                elif tp is not None and open_ >= tp:
                    px, reason = open_, "take_profit_gap"
                elif sl is not None and low <= sl:
                    px, reason = sl, "stop_loss"
                elif tp is not None and high >= tp:
                    px, reason = tp, "take_profit"
            else:
                if sl is not None and open_ >= sl:
                    px, reason = open_, "stop_loss_gap"
                elif tp is not None and open_ <= tp:
                    px, reason = open_, "take_profit_gap"
                elif sl is not None and high >= sl:
                    px, reason = sl, "stop_loss"
                elif tp is not None and low <= tp:
                    px, reason = tp, "take_profit"

            if px is not None:
                # Stops are market orders → slippage; limit targets fill at the level.
                slip = reason.startswith("stop")
                self._close_position(state, symbol, px, ts, reason=reason, bar=bar,
                                     apply_slippage=slip)
            elif cfg.trailing_stop_pct:
                prev = self._best_price.get(symbol, pos.avg_entry_price)
                self._best_price[symbol] = max(prev, high) if is_long else min(prev, low)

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

        # Buy-and-hold benchmark over the same period, same capital.
        closes = df["close"].astype(float)
        bench_curve = self.config.initial_capital * closes / float(closes.iloc[0])

        return PerformanceReport(
            symbol           = symbol,
            config           = self.config,
            metrics          = metrics,
            equity_curve     = equity_series,
            trades           = trades_df,
            signals          = state.signals,
            start_date       = df.index[0],
            end_date         = df.index[-1],
            benchmark_curve  = bench_curve,
            benchmark_return = float(closes.iloc[-1] / closes.iloc[0] - 1),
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

        Splits df into ``n_periods`` consecutive windows of [train | test].
        Any ML ensemble is re-trained on the train slice only; the test slice
        is then traded with the train slice available as indicator history
        (so indicators are warm, but nothing from the future leaks in).
        """
        symbol  = symbol or self._generator.symbol
        reports = []
        step    = len(df) // n_periods

        for i in range(n_periods):
            start = i * step
            mid   = start + int(step * train_pct)
            end   = len(df) if i == n_periods - 1 else (i + 1) * step

            train_df = df.iloc[start:mid]
            logger.info(f"Walk-forward period {i+1}/{n_periods}: "
                        f"train={len(train_df)} bars, test={end - mid} bars")

            ensemble = getattr(self._generator, "_ensemble", None)
            if ensemble is not None and hasattr(ensemble, "train"):
                try:
                    ensemble.train(train_df)
                except Exception as exc:
                    logger.warning(f"Re-train failed: {exc}")

            # Indicator history may reach back before the train slice — it's all past data.
            history = max(self.config.warmup_bars, self.config.lookback_window)
            window = df.iloc[max(0, mid - history):end]
            trade_start = len(window) - (end - mid)
            if end - mid > 10 and trade_start >= self.config.warmup_bars:
                reports.append(self.run(window, symbol, trade_start=trade_start))
            else:
                logger.warning(f"Walk-forward period {i+1}: not enough warm-up history, skipped")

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
