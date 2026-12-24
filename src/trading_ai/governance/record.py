"""
A strategy's track record in its current stage, read from the stored fills.

The gates only look at days **after** the strategy entered its current stage,
so the record is out of sample with respect to whatever was tuned before
(research and backtests happen in earlier stages). Days without trades count
as flat days: they are real, and dropping them would inflate the Sharpe.

Shares still held are valued at each day's close, from the forward record, so
an open loss counts. A held share with no up-to-date price fails the gates that
depend on value.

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
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from functools import cache, partial

from loguru import logger
from sqlalchemy.engine import Engine

from trading_ai.governance.drift import Tracking, tracking
from trading_ai.governance.ledger import ZERO, Book, Fill, dec, fresh_marks, load_fills
from trading_ai.runtime.calendar import MarketCalendar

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
    unpriced: str | None = None                 # why held shares could not be valued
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


# {day: {symbol: closing price}}
Closes = Mapping[date, Mapping[str, Decimal]]


class _Prices:
    """Closing prices walked forward day by day, noting what could not be priced."""

    def __init__(self, closes: Closes, today: date, current: Mapping[str, Decimal]) -> None:
        self.closes, self.today, self.current = closes, today, current
        self.pending = sorted(closes)
        self.marks: dict[str, Decimal] = {}
        self.seen: dict[str, date] = {}
        self.missing: dict[str, date] = {}
        self.calendar = MarketCalendar()

    def _session(self, day: date) -> bool:
        return self.calendar.session_at(datetime.combine(day, time(17), tzinfo=UTC)) is not None

    def at(self, day: date, held: list[str]) -> dict[str, Decimal]:
        """Marks at the close of ``day``; every ``held`` symbol needs one that is not stale."""
        while self.pending and self.pending[0] <= day:
            then = self.pending.pop(0)
            self.marks.update(self.closes[then])
            self.seen.update(dict.fromkeys(self.closes[then], then))
        if day == self.today:
            self.marks.update(self.current)
            self.seen.update(dict.fromkeys(self.current, day))
        due = day
        # Today's session may still be running: the close before it will do.
        if due == self.today:
            due -= timedelta(days=1)
        while not self._session(due):
            due -= timedelta(days=1)
        for sym in held:
            if sym not in self.seen or self.seen[sym] < due:
                self.missing.setdefault(sym, day)
        return self.marks

    @property
    def problem(self) -> str | None:
        if not self.missing:
            return None
        sym, day = min(self.missing.items(), key=lambda kv: (kv[1], kv[0]))
        return (f"No up-to-date price for {sym} on {day.isoformat()}, so losses on shares "
                "still held can't be checked.")


def _held(book: Book, strategy_id: str) -> list[str]:
    return [sym for (sid, sym), pos in book.positions.items() if sid == strategy_id and pos.qty != 0]


def build_record(fills: list[Fill], strategy_id: str, since: datetime, now: datetime, capital: float,
                 marks_now: Mapping[str, Decimal] | None = None,
                 sim: SimReturns | None = None, closes: Closes | None = None) -> StrategyRecord:
    """
    Pure: replay ``fills`` (whole book, time-ordered) and cut out ``strategy_id``'s record.

    With ``closes``, shares still held are valued at each day's close, so a loss
    not yet taken counts; ``marks_now`` are current prices for today. A held share
    with no close (and, today, no current price) sets ``unpriced``. Without
    ``closes`` they stay at their last trade price.
    """
    book = Book()
    i = 0
    # Everything before the stage started only sets up positions and prices.
    while i < len(fills) and fills[i].timestamp < since:
        book.apply(fills[i])
        i += 1
    prices = None if closes is None else _Prices(closes, now.date(), marks_now or {})
    opening = None
    if prices is not None and _held(book, strategy_id):
        opening = prices.at(since.date() - timedelta(days=1), _held(book, strategy_id))
    start_equity = book.equity(strategy_id, opening)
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
        if prices is not None:
            marks: Mapping[str, Decimal] | None = prices.at(d, _held(book, strategy_id))
        else:
            marks = marks_now if n == len(days) - 1 else None
        eq = book.equity(strategy_id, marks)
        pnl = eq - prev
        prev = eq
        daily.append((d, float(pnl / cap) if cap else 0.0))

    first, last_day = (days[0], days[-1]) if days else (since.date(), now.date())
    return StrategyRecord(
        strategy_id=strategy_id, since=since, days=max(0, (now - since).days), trades=trades,
        daily=tuple(daily), commission=float(commission), notional=float(notional),
        net_pnl=float(prev - start_equity),
        sim=sim(strategy_id, first, last_day) if sim is not None else None,
        unpriced=prices.problem if prices is not None else None,
    )


def recorded_closes(engine: Engine) -> Closes:
    """Real closing prices kept by the forward record; empty if there is none."""
    from trading_ai.research.forward.recorder import load_records

    out: dict[date, dict[str, Decimal]] = {}
    try:
        for rec in load_records(engine):
            for sym, rows in rec.bars.items():
                for row in rows:
                    out.setdefault(date.fromisoformat(row[0]), {})[sym] = dec(row[3])
    except Exception as exc:  # noqa: BLE001 - no prices: held shares count as unpriced
        logger.warning(f"governance: cannot read closing prices: {exc}")
        return {}
    return out


class FillsRecordSource:
    """Builds records from the trading database for one book (the paper book)."""

    def __init__(self, engine: Engine, book: str, capital_for: Callable[[str], float],
                 sim: SimReturns | None = None) -> None:
        self.engine, self.book, self.capital_for, self.sim = engine, book, capital_for, sim

    def record(self, strategy_id: str, since: datetime, now: datetime) -> StrategyRecord:
        fills = load_fills(self.engine, self.book, until=now)
        traded = any(f.strategy_id == strategy_id for f in fills)
        record = build_record(fills, strategy_id, since, now, self.capital_for(strategy_id),
                              marks_now=fresh_marks(self.engine, self.book, now), sim=self.sim,
                              closes=recorded_closes(self.engine) if traded else {})
        if self.sim is not None:
            return record
        return replace(record, match=cache(
            partial(tracking, self.engine, self.book, strategy_id, since, now)))
