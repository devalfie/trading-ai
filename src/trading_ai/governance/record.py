"""
A strategy's track record in its current stage, read from the stored fills.

The gates only look at days **after** the strategy entered its current stage,
so the record is out of sample with respect to whatever was tuned before
(research and backtests happen in earlier stages). Days without trades count
as flat days: they are real, and dropping them would inflate the Sharpe.

Daily return = that day's change in the strategy's net P&L / its capital base
(account capital x capital budget, supplied by the caller).

The paper-vs-sim tracking error compares the paper account with the tested
engine replayed on the same prices (``governance/drift.py``). If that has no
answer the gate fails, which is the safe answer. A caller may supply its own
``SimReturns`` source instead.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import cache, partial

from sqlalchemy.engine import Engine

from trading_ai.governance.drift import Tracking, tracking
from trading_ai.governance.ledger import ZERO, Book, Fill, latest_marks, load_fills

# (strategy_id, first day, last day) -> {day: daily return}, or None when there is no sim record
SimReturns = Callable[[str, date, date], Mapping[date, float] | None]


@dataclass(frozen=True)
class StrategyRecord:
    strategy_id: str
    since: datetime
    days: int                                   # calendar days in stage
    trades: int                                 # fills in stage
    daily: tuple[tuple[date, float], ...]       # (day, return) incl. flat days
    commission: float = 0.0
    notional: float = 0.0
    net_pnl: float = 0.0
    sim: Mapping[date, float] | None = field(default=None)
    # Asks governance/drift.py, only when a rule needs the answer (it reads the whole record).
    match: Callable[[], Tracking] | None = field(default=None, compare=False)

    @property
    def unmatched(self) -> str | None:
        """Why the paper account has no comparison, if it was asked and had none."""
        return None if self.sim is not None or self.match is None else self.match().why_not

    @property
    def returns(self) -> list[float]:
        return [r for _, r in self.daily]

    @property
    def cost_bps(self) -> float | None:
        return None if self.notional <= 0 else self.commission / self.notional * 1e4

    def max_drawdown(self) -> float:
        """Worst peak-to-trough fall of compounded strategy equity (0.1 = 10%)."""
        eq, peak, worst = 1.0, 1.0, 0.0
        for r in self.returns:
            eq *= 1.0 + r
            peak = max(peak, eq)
            if peak > 0:
                worst = max(worst, (peak - eq) / peak)
        return worst

    def worst_day(self) -> float:
        """Largest single-day loss as a positive share (0.02 = lost 2%)."""
        return max([0.0] + [-r for r in self.returns])

    def tracking_error(self) -> float | None:
        """Annualised std of (paper - sim) daily returns over days both have. None = no sim
        record, or evidence too thin or too drifted for a gate (see ``unmatched``)."""
        if self.sim is not None:
            diffs = [r - self.sim[d] for d, r in self.daily if d in self.sim]
        else:
            if self.match is None or self.match().why_not is not None:
                return None
            diffs = [paper - tested for paper, tested in self.match().days.values()]
        return _annualised_std(diffs)

    def drift_breach(self, limit: float) -> str | None:
        """Why this record should be demoted for straying from the test, or None.
        Uses every compared day, including those too drifted to pass a gate."""
        if self.sim is not None or self.match is None:
            error = self.tracking_error()
            found = None
        else:
            found = self.match()
            error = _annualised_std([p - t for p, t in found.days.values()])
        if error is not None and error > limit:
            return f"tracking error vs sim {error:.1%} above {limit:.1%}"
        return found.drifting if found is not None else None


def _annualised_std(diffs: list[float]) -> float | None:
    if len(diffs) < 2:
        return None
    mean = sum(diffs) / len(diffs)
    var = sum((x - mean) ** 2 for x in diffs) / (len(diffs) - 1)
    return math.sqrt(var) * math.sqrt(252)


def _days(start: date, end: date, active: set[date]) -> list[date]:
    """Weekdays from start to end, plus any day with a fill (crypto trades at weekends)."""
    out, d = [], start
    while d <= end:
        if d.weekday() < 5 or d in active:
            out.append(d)
        d += timedelta(days=1)
    return out


def build_record(fills: list[Fill], strategy_id: str, since: datetime, now: datetime, capital: float,
                 marks_now: Mapping[str, Decimal] | None = None,
                 sim: SimReturns | None = None) -> StrategyRecord:
    """Pure: replay ``fills`` (whole book, time-ordered) and cut out ``strategy_id``'s record."""
    book = Book()
    i = 0
    # Everything before the stage started only sets up positions and prices.
    while i < len(fills) and fills[i].timestamp < since:
        book.apply(fills[i])
        i += 1
    start_equity = book.equity(strategy_id)
    in_stage = fills[i:]
    active = {f.timestamp.date() for f in in_stage}
    days = _days(since.date(), now.date(), active)

    daily: list[tuple[date, float]] = []
    trades, commission, notional = 0, ZERO, ZERO
    prev = start_equity
    cap = Decimal(repr(capital)) if capital > 0 else Decimal(0)
    for n, d in enumerate(days):
        while i < len(fills) and fills[i].timestamp.date() <= d:
            f = fills[i]
            book.apply(f)
            if f.strategy_id == strategy_id:
                trades += 1
                commission += f.commission
                notional += f.quantity * f.price
            i += 1
        last = n == len(days) - 1
        eq = book.equity(strategy_id, marks_now if last else None)
        pnl = eq - prev
        prev = eq
        daily.append((d, float(pnl / cap) if cap else 0.0))

    first, last_day = (days[0], days[-1]) if days else (since.date(), now.date())
    return StrategyRecord(
        strategy_id=strategy_id, since=since, days=max(0, (now - since).days), trades=trades,
        daily=tuple(daily), commission=float(commission), notional=float(notional),
        net_pnl=float(prev - start_equity),
        sim=sim(strategy_id, first, last_day) if sim is not None else None,
    )


class FillsRecordSource:
    """Builds records from the trading database for one book (the paper book)."""

    def __init__(self, engine: Engine, book: str, capital_for: Callable[[str], float],
                 sim: SimReturns | None = None) -> None:
        self.engine, self.book, self.capital_for, self.sim = engine, book, capital_for, sim

    def record(self, strategy_id: str, since: datetime, now: datetime) -> StrategyRecord:
        fills = load_fills(self.engine, self.book, until=now)
        record = build_record(fills, strategy_id, since, now, self.capital_for(strategy_id),
                              marks_now=latest_marks(self.engine, self.book), sim=self.sim)
        if self.sim is not None:
            return record
        return replace(record, match=cache(
            partial(tracking, self.engine, self.book, strategy_id, since, now)))
