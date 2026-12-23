"""
trading_ai.analytics.performance
================================
Pure functions that turn stored balance snapshots and closed trades into
the numbers the phone shows: equity curve, daily P&L and headline
performance statistics.

Inputs are plain dicts as returned by ``TradingStore`` so this module has
no database dependency and is easy to test.

Cash flows (deposits and withdrawals) are passed separately: they change
equity but are not profit, so every P&L and return figure here removes
them first.
"""

from __future__ import annotations

import math
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

TRADING_DAYS = 252

RANGES: dict[str, timedelta | None] = {
    "1d": timedelta(days=1),
    "1w": timedelta(weeks=1),
    "1m": timedelta(days=31),
    "3m": timedelta(days=92),
    "1y": timedelta(days=366),
    "all": None,
}


@dataclass(frozen=True)
class Flow:
    """A deposit (+) or withdrawal (−) that changed equity without being P&L."""
    timestamp: datetime
    amount: float


def _utc(ts: datetime) -> datetime:
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


# ── equity curve ─────────────────────────────────────────────

def equity_curve(rows: Sequence[dict[str, Any]], max_points: int = 500) -> list[dict[str, Any]]:
    """
    Balance snapshots → ``[{t, equity, cash}]`` oldest first, thinned to at
    most ``max_points`` (always keeping the first and last point so the
    chart's ends are exact).
    """
    pts: list[dict[str, Any]] = [
        {"t": _utc(r["timestamp"]), "equity": float(r["equity"]), "cash": float(r["cash"])}
        for r in rows]
    pts.sort(key=lambda p: p["t"])
    if len(pts) <= max_points or max_points < 2:
        return pts
    step = (len(pts) - 1) / (max_points - 1)
    return [pts[round(i * step)] for i in range(max_points)]


# ── daily P&L ────────────────────────────────────────────────

def daily_pnl(rows: Sequence[dict[str, Any]], trades: Iterable[dict[str, Any]] = (),
              flows: Iterable[Flow] = (),
              interest: Iterable[Flow] = ()) -> list[dict[str, Any]]:
    """
    One row per UTC day that has snapshots, oldest first:
    ``{date, start_equity, end_equity, net_flows, pnl, pnl_pct, realised_pnl, trades}``.

    A day's P&L = end equity − previous day's end equity − deposits +
    withdrawals − interest on idle cash that day, so ``pnl`` is what trading
    (and holding) made. The first day starts from its first snapshot.
    """
    earned = [(_utc(f.timestamp), f.amount) for f in interest]
    by_day: dict[date, list[tuple[datetime, float]]] = {}
    for r in rows:
        ts = _utc(r["timestamp"])
        by_day.setdefault(ts.date(), []).append((ts, float(r["equity"])))
    flow_by_day: dict[date, float] = {}
    for f in flows:
        d = _utc(f.timestamp).date()
        flow_by_day[d] = flow_by_day.get(d, 0.0) + f.amount
    realised: dict[date, tuple[float, int]] = {}
    for t in trades:
        d = _utc(t["exit_time"]).date()
        pnl, n = realised.get(d, (0.0, 0))
        realised[d] = (pnl + float(t["net_pnl"]), n + 1)

    out: list[dict[str, Any]] = []
    prev_end: float | None = None
    for d in sorted(by_day):
        pts = sorted(by_day[d])
        start = prev_end if prev_end is not None else pts[0][1]
        end = pts[-1][1]
        flows_d = flow_by_day.get(d, 0.0)
        # Interest already inside the first snapshot is not part of the change.
        interest_d = sum(a for at, a in earned
                         if at.date() == d and (prev_end is not None or at > pts[0][0]))
        pnl = end - start - flows_d - interest_d
        base = start + max(flows_d, 0.0)  # deposits add to capital at risk that day
        r_pnl, r_n = realised.get(d, (0.0, 0))
        out.append({
            "date": d.isoformat(),
            "start_equity": start,
            "end_equity": end,
            "net_flows": flows_d,
            "interest": interest_d,
            "pnl": pnl,
            "pnl_pct": pnl / base if base > 0 else 0.0,
            "realised_pnl": r_pnl,
            "trades": r_n,
        })
        prev_end = end
    return out


# ── headline statistics ─────────────────────────────────────

def max_drawdown(equities: Sequence[float]) -> float:
    peak, worst = -math.inf, 0.0
    for e in equities:
        peak = max(peak, e)
        if peak > 0:
            worst = max(worst, (peak - e) / peak)
    return worst


def sharpe(daily_returns: Sequence[float]) -> float | None:
    """Annualised Sharpe of daily returns (risk-free 0). None if < 5 days or flat."""
    n = len(daily_returns)
    if n < 5:
        return None
    mean = sum(daily_returns) / n
    var = sum((r - mean) ** 2 for r in daily_returns) / (n - 1)
    if var <= 0:
        return None
    return mean / math.sqrt(var) * math.sqrt(TRADING_DAYS)


def sortino(daily_returns: Sequence[float]) -> float | None:
    n = len(daily_returns)
    if n < 5:
        return None
    mean = sum(daily_returns) / n
    downside = [min(r, 0.0) ** 2 for r in daily_returns]
    dd = math.sqrt(sum(downside) / n)
    if dd <= 0:
        return None
    return mean / dd * math.sqrt(TRADING_DAYS)


def performance_summary(rows: Sequence[dict[str, Any]], trades: Sequence[dict[str, Any]],
                        flows: Iterable[Flow] = (),
                        interest: Iterable[Flow] = (),
                        sleeve: Collection[str] = ()) -> dict[str, Any]:
    """``sleeve``: the fund sleeve's symbols, kept out of the signal trade figures."""
    flows = list(flows)
    days = daily_pnl(rows, trades, flows, interest)
    rets = [d["pnl_pct"] for d in days[1:]] if len(days) > 1 else []
    # Drawdown on trading results: a withdrawal isn't a loss, interest doesn't hide one.
    adj, cum = [], 0.0
    for d in days:
        cum += d["net_flows"] + d["interest"]
        adj.append(d["end_equity"] - cum)

    held = [float(t["net_pnl"]) for t in trades if t.get("symbol") in sleeve]
    pnls = [float(t["net_pnl"]) for t in trades if t.get("symbol") not in sleeve]
    wins = [p for p in pnls if p > 0]
    losses = [-p for p in pnls if p < 0]
    gross_win, gross_loss = sum(wins), sum(losses)
    n = len(pnls)

    start_eq: float | None = days[0]["start_equity"] if days else None
    end_eq: float | None = days[-1]["end_equity"] if days else None
    net_flows = sum(f.amount for f in flows)
    earned = sum(d["interest"] for d in days)
    total_pnl = (end_eq - start_eq - net_flows - earned
                 if end_eq is not None and start_eq is not None else 0.0)

    return {
        "start_equity": start_eq,
        "end_equity": end_eq,
        "net_deposits": net_flows,
        "interest": earned,
        "total_pnl": total_pnl,
        "total_return": (total_pnl / (start_eq + max(net_flows, 0.0))
                         if start_eq else 0.0),
        "realised_pnl": sum(pnls),
        "sleeve_trades": len(held),
        "sleeve_realised_pnl": sum(held),
        "trades": n,
        "win_rate": len(wins) / n if n else 0.0,
        "avg_win": gross_win / len(wins) if wins else 0.0,
        "avg_loss": gross_loss / len(losses) if losses else 0.0,
        "profit_factor": (gross_win / gross_loss) if gross_loss > 0 else None,
        "expectancy": sum(pnls) / n if n else 0.0,
        "best_trade": max(pnls) if pnls else None,
        "worst_trade": min(pnls) if pnls else None,
        "max_drawdown": max_drawdown(adj),
        "sharpe": sharpe(rets),
        "sortino": sortino(rets),
        "days": len(days),
    }


def exposure_by_symbol(positions: Iterable[Any], equity: float) -> list[dict[str, Any]]:
    """Open positions → share of equity per symbol, largest first (shorts negative)."""
    out = []
    for p in positions:
        value = abs(p.market_value)
        signed = value if getattr(p.side, "value", p.side) == "buy" else -value
        out.append({"symbol": p.symbol, "market_value": signed,
                    "pct_of_equity": signed / equity if equity > 0 else 0.0})
    out.sort(key=lambda r: abs(r["market_value"]), reverse=True)
    return out


def range_start(range_key: str, now: datetime | None = None) -> datetime | None:
    if range_key not in RANGES:
        raise ValueError(f"range must be one of {', '.join(RANGES)}")
    span = RANGES[range_key]
    return None if span is None else (now or datetime.now(UTC)) - span
