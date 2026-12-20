"""
``Backtester`` on the live engine.

:func:`live_backtest` answers the legacy ``Backtester.run`` contract (one
generator, one symbol, a ``BacktestConfig``, an optional ``trade_start``) by
replaying the bars through :class:`SimRunner`, i.e. ``TradingService.run_cycle``
→ ``DecisionEngine`` with the live risk manager, pre-trade gate, cooldown,
daily cap and protective exits. It returns the same ``PerformanceReport``, so
existing research code keeps working while measuring what would really trade.
"""

from __future__ import annotations

from typing import Any

import pandas as pd
from loguru import logger

from trading_ai.backtesting.metrics import MetricsCalculator, PerformanceReport
from trading_ai.brokers.paper import CommissionModel
from trading_ai.core.models import TimeFrame
from trading_ai.sim.broker import FixedSlippage
from trading_ai.sim.runner import OrderRecord, SimRunner


def infer_timeframe(index: pd.Index) -> TimeFrame:
    """The TimeFrame whose length is closest to the median bar spacing."""
    if len(index) < 2:
        return TimeFrame.D1
    step = pd.Series(pd.DatetimeIndex(index)).diff().dropna().median().total_seconds()
    if step >= 2.5 * 86_400:          # business-day gaps (weekends) still mean daily bars
        return TimeFrame.W1 if step >= 5 * 86_400 else TimeFrame.D1
    return min((tf for tf in TimeFrame if tf.seconds <= 604_800),
               key=lambda tf: abs(tf.seconds - step))


def round_trips(orders: list[OrderRecord]) -> pd.DataFrame:
    """Closed trades from filled orders (average-cost netting per symbol)."""
    book: dict[str, dict[str, Any]] = {}
    rows: list[dict[str, Any]] = []
    for o in orders:
        if o.status not in ("filled", "partial") or o.price is None or o.quantity <= 0:
            continue
        signed = o.quantity if o.side == "buy" else -o.quantity
        pos = book.setdefault(o.symbol, {"qty": 0.0, "avg": 0.0, "opened": o.time, "comm": 0.0})
        qty = pos["qty"]
        if qty == 0 or (qty > 0) == (signed > 0):          # open or add
            new = qty + signed
            pos["avg"] = (pos["avg"] * abs(qty) + o.price * abs(signed)) / abs(new)
            pos["qty"] = new
            pos["comm"] += o.commission
            if qty == 0:
                pos["opened"] = o.time
            continue
        closed = min(abs(signed), abs(qty))
        direction = 1.0 if qty > 0 else -1.0
        entry_comm = pos["comm"] * closed / abs(qty)
        exit_comm = o.commission * closed / abs(signed)
        pnl = (o.price - pos["avg"]) * closed * direction - entry_comm - exit_comm
        rows.append({
            "symbol": o.symbol, "side": "buy" if qty > 0 else "sell", "quantity": closed,
            "entry_price": pos["avg"], "exit_price": o.price, "entry_time": pos["opened"],
            "exit_time": o.time, "pnl": pnl,
            "pnl_pct": pnl / (pos["avg"] * closed) if pos["avg"] else 0.0,
            "commission": entry_comm + exit_comm, "reason": o.notes,
        })
        pos["comm"] -= entry_comm
        rest = qty + signed
        if abs(rest) < 1e-9:
            book[o.symbol] = {"qty": 0.0, "avg": 0.0, "opened": o.time, "comm": 0.0}
        elif (rest > 0) != (qty > 0):                      # flipped through zero
            book[o.symbol] = {"qty": rest, "avg": o.price, "opened": o.time,
                              "comm": o.commission - exit_comm}
        else:
            pos["qty"] = rest
    return pd.DataFrame(rows)


def live_backtest(generator: Any, df: pd.DataFrame, symbol: str, config: Any,
                  trade_start: int | None = None) -> PerformanceReport:
    """Run ``generator`` on ``df`` through the live engine; see module docstring."""
    from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig

    ignored = [n for n, on in (("sizing_mode='vol_target'", config.sizing_mode == "vol_target"),
                               ("trailing_stop_pct", bool(config.trailing_stop_pct)),
                               ("max_holding_bars", bool(config.max_holding_bars))) if on]
    if ignored:
        logger.warning(f"Live-engine backtest ignores legacy-only settings: {', '.join(ignored)} "
                       "(use engine='legacy' to study them)")
    start = max(config.warmup_bars, trade_start or 0)
    if start >= len(df) - 1:
        raise ValueError(f"Not enough bars to backtest: have {len(df)}, "
                         f"trading starts at bar {start}")
    tf = infer_timeframe(df.index)
    fill = "next_open" if config.fill_mode == "next_open" else "close"
    engine_cfg = EngineConfig(primary_timeframe=tf, allow_short=config.allow_short,
                              max_signals_per_day=config.max_trades_per_day)

    def factory(broker: Any, clock: Any) -> DecisionEngine:
        return DecisionEngine(broker, {symbol: generator}, risk_params=config.risk_params,
                              config=engine_cfg, initial_capital=config.initial_capital,
                              clock=clock)

    runner = SimRunner(
        factory, timeframe=tf, initial_capital=config.initial_capital,
        commission=CommissionModel(pct_fee=config.commission_pct),
        slippage=FixedSlippage(bps=(config.slippage_pct + config.spread_pct) * 10_000),
        fill_timing=fill,  # type: ignore[arg-type]
        warmup_bars=start, max_history=config.lookback_window or None,
    )
    res = runner.run({symbol: df})

    first = pd.Series([config.initial_capital], index=[df.index[start - 1]], dtype=float)
    equity = pd.concat([first, res.equity])
    equity.index = pd.DatetimeIndex(equity.index)
    trades = round_trips(res.orders)
    metrics = MetricsCalculator(periods_per_year=config.periods_per_year).compute(
        equity_curve=equity, trades=trades, initial_capital=config.initial_capital)
    scored = df.loc[equity.index[0]:equity.index[-1]]   # next-open fills skip the last bar
    closes = scored["close"].astype(float)
    bench = config.initial_capital * closes / float(closes.iloc[0])
    in_market = _exposure(res.orders, equity.index)
    return PerformanceReport(
        symbol=symbol, config=config, metrics=metrics, equity_curve=equity, trades=trades,
        signals=res.signal_log, start_date=scored.index[0], end_date=scored.index[-1],
        benchmark_curve=bench, benchmark_return=float(closes.iloc[-1] / closes.iloc[0] - 1),
        exposure=in_market,
    )


def _exposure(orders: list[OrderRecord], index: pd.DatetimeIndex) -> float:
    """Fraction of equity points at which a position was open."""
    if len(index) == 0:
        return 0.0
    qty = 0.0
    held = pd.Series(0.0, index=index)
    for o in orders:
        if o.status not in ("filled", "partial"):
            continue
        qty += o.quantity if o.side == "buy" else -o.quantity
        held.loc[held.index >= o.time] = 0.0 if abs(qty) < 1e-9 else 1.0
    return float(held.mean())
