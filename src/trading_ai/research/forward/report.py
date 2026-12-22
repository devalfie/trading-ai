"""Score the forward record: return, worst fall and Sharpe, each with an interval."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta

import numpy as np
import pandas as pd
from sqlalchemy.engine import Engine

from trading_ai.research.forward.book import Book, replay
from trading_ai.research.forward.recorder import load_records
from trading_ai.runtime.calendar import MarketCalendar
from trading_ai.storage.chain import ChainReport, verify_audit_log

YEAR = 252
MIN_DAYS = 40            # fewer daily returns than this: no intervals, no Sharpe
BLOCK = 10               # bootstrap block, keeps volatility clustering
N_BOOT = 2000
BENCHMARKS = ("tbill", "spy", "sixty_forty")

Interval = tuple[float, float]


@dataclass
class ArmScore:
    name: str
    days: int
    total_return: float
    max_drawdown: float                       # negative number
    trades: int
    configs: int                              # configurations the record mixes
    return_ci: Interval | None = None         # annualised
    drawdown_ci: Interval | None = None       # over a period of this length
    sharpe: float | None = None               # excess over T-bills
    sharpe_ci: Interval | None = None
    versus: dict[str, tuple[float, Interval]] = field(default_factory=dict)  # annual gap


@dataclass
class Report:
    chain: ChainReport
    scores: list[ArmScore]
    first: str = ""
    last: str = ""
    missed: int = 0                           # sessions with no record
    late: int = 0
    sources: tuple[str, ...] = ()


def _quantiles(values: np.ndarray) -> Interval:
    lo, hi = np.quantile(values, [0.025, 0.975])
    return float(lo), float(hi)


def _samples(n: int, seed: int = 7) -> np.ndarray:
    """Moving-block bootstrap indices, shape (N_BOOT, n). Shared by all arms so
    that differences between arms are paired."""
    block = min(BLOCK, n // 4)
    rng = np.random.default_rng(seed)
    starts = rng.integers(0, n - block + 1, size=(N_BOOT, math.ceil(n / block)))
    idx: np.ndarray = (starts[:, :, None] + np.arange(block)).reshape(N_BOOT, -1)[:, :n]
    return idx


def _drawdown(returns: np.ndarray) -> np.ndarray:
    equity = np.cumprod(1 + returns, axis=-1)
    equity = np.concatenate([np.ones((*equity.shape[:-1], 1)), equity], axis=-1)
    worst: np.ndarray = (equity / np.maximum.accumulate(equity, axis=-1) - 1).min(axis=-1)
    return worst


def _sharpe(excess: np.ndarray) -> np.ndarray:
    sd = excess.std(axis=-1, ddof=1)
    out: np.ndarray = np.where(sd > 1e-12, excess.mean(axis=-1) / np.where(sd > 1e-12, sd, 1), 0.0)
    return out * math.sqrt(YEAR)


def score(book: Book, names: Sequence[str] | None = None) -> list[ArmScore]:
    curves = {n: pd.Series(dict(a.curve)) for n, a in book.accounts.items()}
    returns = {n: c.pct_change().dropna() for n, c in curves.items()}
    out = []
    for name in names or list(book.accounts):
        acct, curve, r = book.accounts[name], curves[name], returns[name]
        s = ArmScore(name, len(r), float(curve.iloc[-1] - 1),
                     float(_drawdown(r.to_numpy())) if len(r) else 0.0,
                     acct.trades, len(acct.configs))
        if len(r) >= MIN_DAYS:
            idx = _samples(len(r))
            boot = r.to_numpy()[idx]
            s.return_ci = _quantiles(boot.mean(axis=1) * YEAR)
            s.drawdown_ci = _quantiles(_drawdown(boot))
            cash = returns.get("tbill")
            if name != "tbill" and cash is not None:
                excess = (r - cash.reindex(r.index).fillna(0.0)).to_numpy()
                s.sharpe = float(_sharpe(excess))
                s.sharpe_ci = _quantiles(_sharpe(excess[idx]))
            for other in BENCHMARKS:
                if other != name and other in returns:
                    gap = (r - returns[other].reindex(r.index)).to_numpy()
                    if not np.isnan(gap).any():
                        s.versus[other] = (float(gap.mean() * YEAR),
                                           _quantiles(gap[idx].mean(axis=1) * YEAR))
        out.append(s)
    return out


def years_needed(sharpe: float) -> float:
    """Years of daily data to show a Sharpe above zero at 95% one-sided confidence."""
    return (1.645 / sharpe) ** 2 * (1 + sharpe ** 2 / 2)


def verdict(s: ArmScore) -> str:
    if s.sharpe is None or s.sharpe_ci is None:
        return f"{s.name}: too few days ({s.days}) to say anything."
    beaten = [b for b in BENCHMARKS if b in s.versus and s.versus[b][1][0] > 0]
    if s.sharpe_ci[0] > 0 and s.days >= YEAR and len(beaten) == len(s.versus) and beaten:
        return f"{s.name}: ahead of T-bills, SPY and 60/40 beyond the noise."
    need = f" At this Sharpe, proof takes about {years_needed(s.sharpe):.1f} years." \
        if s.sharpe > 0.05 else ""
    return f"{s.name}: does not show skill yet.{need}"


def build(engine: Engine, calendar: MarketCalendar | None = None) -> Report:
    calendar = calendar or MarketCalendar()
    chain = verify_audit_log(engine)
    book = replay(load_records(engine), calendar)
    if not book.days:
        return Report(chain, [])
    missed, day = 0, book.days[0]
    have = set(book.days)
    while day < book.days[-1]:
        day += timedelta(days=1)
        if day not in have and calendar.session_at(datetime.combine(day, time(17), tzinfo=UTC)) is not None:
            missed += 1
    return Report(chain, score(book), book.days[0].isoformat(), book.days[-1].isoformat(),
                  missed, len(book.late), tuple(sorted(book.sources)))


def _pct(x: float) -> str:
    return f"{x:+.2%}"


def _ci(ci: Interval | None, fmt: str = "pct") -> str:
    if ci is None:
        return "-"
    return f"{_pct(ci[0])} to {_pct(ci[1])}" if fmt == "pct" else f"{ci[0]:.2f} to {ci[1]:.2f}"


def markdown(rep: Report) -> str:
    lines = ["# Forward paper record", ""]
    if not rep.chain.ok:
        lines += [f"**AUDIT CHAIN BROKEN: {rep.chain.summary()}** Do not trust these numbers.", ""]
    if not rep.scores:
        return "\n".join([*lines, "Nothing recorded yet."])
    lines += [f"{rep.first} to {rep.last}. Sessions with no record: {rep.missed}. "
              f"Records written too late (orders ignored): {rep.late}. "
              f"Prices: {', '.join(rep.sources)}.",
              f"Audit head: `{rep.chain.head}`", "",
              "Intervals are 95%. Sharpe is measured over T-bills.", "",
              "| Arm | Days | Return | Yearly return (95%) | Worst fall | Worst fall (95%) "
              "| Sharpe | Sharpe (95%) | Trades |",
              "|---|---|---|---|---|---|---|---|---|"]
    for s in rep.scores:
        lines.append(
            f"| {s.name} | {s.days} | {_pct(s.total_return)} | {_ci(s.return_ci)} "
            f"| {_pct(s.max_drawdown)} | {_ci(s.drawdown_ci)} "
            f"| {'-' if s.sharpe is None else format(s.sharpe, '.2f')} "
            f"| {_ci(s.sharpe_ci, 'num')} | {s.trades} |")
    engines = [s for s in rep.scores if s.name not in BENCHMARKS]
    gaps = [f"- {s.name} minus {b}: {_pct(mean)} a year ({_ci(ci)})"
            for s in engines for b, (mean, ci) in s.versus.items()]
    if gaps:
        lines += ["", "## Against the benchmarks", "", *gaps]
    lines += ["", "## What this shows", "", *[f"- {verdict(s)}" for s in engines]]
    mixed = [f"{s.name} ({s.configs})" for s in engines if s.configs > 1]
    if mixed:
        lines.append(f"- The record mixes several configurations: {', '.join(mixed)}.")
    lines.append("- Fills are modelled (next open plus costs). Idle cash in engine arms earns "
                 "nothing.")
    return "\n".join(lines)
