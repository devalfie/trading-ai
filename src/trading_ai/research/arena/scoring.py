"""Fixed scoring for one window run. Every arena number comes from here."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from trading_ai.backtesting.research import (
    bootstrap_sharpe_ci,
    deflated_sharpe_ratio,
    sharpe_ratio,
)
from trading_ai.research.arena.engine import CAPITAL, WindowRun
from trading_ai.sim.backtest import round_trips


def gross_exposure(run: WindowRun) -> pd.Series:
    """Sum of |position value| / equity at each equity point (from filled orders)."""
    idx = run.equity.index
    closes = pd.DataFrame({s: df["close"] for s, df in run.tape.items()}).reindex(idx).ffill()
    qty = pd.DataFrame(0.0, index=idx, columns=closes.columns)
    for o in run.orders:
        if o.status not in ("filled", "partial") or o.quantity <= 0:
            continue
        signed = o.quantity if o.side == "buy" else -o.quantity
        qty.loc[qty.index >= pd.Timestamp(o.time), o.symbol] += signed
    value = (qty.abs() * closes).sum(axis=1)
    return (value / run.equity).fillna(0.0)


def score(run: WindowRun, n_trials: int = 1, trial_sharpe_std: float | None = None
          ) -> dict[str, Any]:
    eq = run.equity
    rets = eq.pct_change().dropna()
    years = max((eq.index[-1] - eq.index[0]).days / 365.25, 1e-9) if len(eq) > 1 else 1e-9
    trades = round_trips(run.orders)
    filled = [o for o in run.orders if o.status in ("filled", "partial") and o.price]
    traded = sum(abs(o.quantity * (o.price or 0.0)) for o in filled)
    expo = gross_exposure(run) if len(eq) else pd.Series(dtype=float)
    closes = {s: df.loc[eq.index[0]:eq.index[-1], "close"] for s, df in run.tape.items()}
    hold = [float(c.iloc[-1] / c.iloc[0] - 1) for c in closes.values() if len(c) > 1]
    bh_total = float(np.mean(hold)) if hold else 0.0
    end = float(eq.iloc[-1]) if len(eq) else CAPITAL
    cagr = (end / CAPITAL) ** (1 / years) - 1
    bh_cagr = (1 + bh_total) ** (1 / years) - 1 if bh_total > -1 else -1.0
    ok = len(rets) > 20 and float(rets.std()) > 0
    lo, hi = bootstrap_sharpe_ci(rets) if ok else (float("nan"), float("nan"))
    out: dict[str, Any] = {
        "start": str(eq.index[0].date()) if len(eq) else None,
        "end": str(eq.index[-1].date()) if len(eq) else None,
        "sharpe": float(sharpe_ratio(rets)) if ok else 0.0,
        "sharpe_ci": [_num(lo), _num(hi)],
        "dsr": float(deflated_sharpe_ratio(rets, n_trials=max(1, n_trials),
                                           trial_sharpes_std=trial_sharpe_std)) if ok else 0.0,
        "n_trials": n_trials,
        "cagr": float(cagr),
        "total_return": end / CAPITAL - 1,
        "max_drawdown": float((eq / eq.cummax() - 1).min()) if len(eq) else 0.0,
        "exposure": float(expo.mean()) if len(expo) else 0.0,
        "time_in_market": float((expo > 1e-9).mean()) if len(expo) else 0.0,
        "turnover": float(traded / float(eq.mean()) / years) if len(eq) else 0.0,
        "orders": len(run.orders),
        "trades": int(len(trades)),
        "win_rate": float((trades.pnl > 0).mean()) if len(trades) else None,
        "profit_factor": _pf(trades),
        "buy_hold_cagr": float(bh_cagr),
        "vs_buy_hold_cagr": float(cagr - bh_cagr),
        "errors": len(run.errors),
    }
    return out


def _pf(trades: pd.DataFrame) -> float | None:
    if not len(trades):
        return None
    gain, loss = trades.pnl[trades.pnl > 0].sum(), -trades.pnl[trades.pnl <= 0].sum()
    return float(gain / loss) if loss > 0 else None


def _num(x: float) -> float | None:
    return None if x is None or math.isnan(x) else float(x)
