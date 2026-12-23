"""
Is the engine beating cash or a share fund, in pounds? The forward record's
answer, in the shape a screen can draw. Read only.

An answer is withheld until there is enough record: below ``MIN_DAYS`` nothing
is judged, and "ahead" or "behind" needs a year (``PROOF_DAYS``) as well as a
gap whose 95% interval excludes zero.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

import pandas as pd
from sqlalchemy.engine import Engine

from trading_ai.research.forward import report
from trading_ai.research.forward.book import replay
from trading_ai.research.forward.recorder import load_records
from trading_ai.runtime.calendar import MarketCalendar
from trading_ai.storage.chain import verify_audit_log

MIN_DAYS = report.MIN_DAYS          # fewer daily returns than this: no judgement
PROOF_DAYS = report.YEAR            # fewer than this: never "ahead" or "behind"
MAX_POINTS = 260                    # enough for a phone-width line


@dataclass(frozen=True)
class Comparison:
    key: str                        # "cash", "fund" or "mix"
    label: str
    engine: float                   # total return over the record, in pounds
    other: float
    gap_low: float | None           # 95% interval of the yearly gap, engine minus other
    gap_high: float | None
    state: str                      # "too_early", "unclear", "ahead" or "behind"
    sentence: str


@dataclass(frozen=True)
class Point:
    """Total return since the record began, at one close."""

    day: date
    engine: float
    cash: float
    fund: float
    mix: float


@dataclass(frozen=True)
class Scorecard:
    status: str       # no_record, untrusted, too_early, no_trades, unclear, ahead, behind
    headline: str
    detail: str
    days: int = 0                   # daily returns judged
    trades: int = 0
    missed: int = 0                 # market days with no record
    late: int = 0                   # records written too late: their orders are ignored
    chain_ok: bool = True           # the stored history still matches its fingerprints
    first: date | None = None
    last: date | None = None        # date of the newest record
    sources: tuple[str, ...] = ()   # where the prices came from
    comparisons: dict[str, Comparison] = field(default_factory=dict)  # "cash", "fund", "mix"
    points: tuple[Point, ...] = ()


def _state(days: int, low: float | None, high: float | None) -> str:
    if days < MIN_DAYS or low is None or high is None:
        return "too_early"
    if days >= PROOF_DAYS and low > 0:
        return "ahead"
    if days >= PROOF_DAYS and high < 0:
        return "behind"
    return "unclear"


def _compare(key: str, label: str, engine: pd.Series, other: pd.Series) -> Comparison:
    y = report.against(label, engine, other)
    low, high = y.gap_ci or (None, None)
    state = _state(y.days, low, high)
    sentence = {"ahead": "Ahead by more than luck would explain.",
                "behind": "Behind by more than luck would explain."}.get(state, report.how_sure(y))
    return Comparison(key, label, y.engine, y.other, low, high, state, sentence)


def _points(series: report.PoundSeries) -> tuple[Point, ...]:
    columns = (series.engine, series.cash, series.fund, series.mix)
    totals = [(1 + c.reindex(series.engine.index).fillna(0.0)).cumprod() - 1 for c in columns]
    rows = [Point(series.start, 0.0, 0.0, 0.0, 0.0)]
    rows += [Point(day, *(float(t.iloc[i]) for t in totals))
             for i, day in enumerate(series.engine.index)]
    if len(rows) <= MAX_POINTS:
        return tuple(rows)
    step = (len(rows) - 1) / (MAX_POINTS - 1)
    return tuple(rows[round(i * step)] for i in range(MAX_POINTS))


def _verdict(days: int, trades: int,
             comparisons: dict[str, Comparison]) -> tuple[str, str, str]:
    if days < MIN_DAYS:
        return ("too_early", "Too early to tell",
                f"{days} of the {MIN_DAYS} market days needed before any judgement. Calling it "
                f"ahead or behind takes about a year ({PROOF_DAYS} days).")
    if not trades:
        return ("no_trades", "Nothing to judge yet", "The engine has not traded.")
    # The plain share fund takes far more risk, so it is shown but does not decide.
    deciding = {"cash": "cash", "mix": "a share fund at the same risk"}
    behind = [name for key, name in deciding.items() if comparisons[key].state == "behind"]
    if behind:
        return ("behind", f"No: behind {' and '.join(behind)}",
                "The gap is larger than luck would explain.")
    if all(comparisons[key].state == "ahead" for key in deciding):
        return ("ahead", "Yes: ahead of cash and of a share fund at the same risk",
                "The gap is larger than luck would explain. This alone does not unlock "
                "real money.")
    return ("unclear", "No clear answer yet",
            "It has not beaten both cash and a share fund at the same risk by more than "
            "luck would explain over a year or more.")


def scorecard(engine: Engine, calendar: MarketCalendar | None = None, *,
              since: date | None = None) -> Scorecard:
    """
    Score the record. With ``since``, only what happened from that day's close on
    is judged (the holdings carried into it are kept).
    """
    calendar = calendar or MarketCalendar()
    records = load_records(engine)
    counted = [r for r in records if since is None or r.asof >= since]
    if not counted:
        return Scorecard("no_record", "No record yet",
                         "The daily record has not started. The computer that runs the engine "
                         "writes it after each US market close.")
    first, last = counted[0].asof, counted[-1].asof
    if not verify_audit_log(engine).ok:
        return Scorecard("untrusted", "The record can't be trusted",
                         "The stored history no longer matches its fingerprints, so no figures "
                         "are shown.", chain_ok=False, first=first, last=last)
    book = replay(records, calendar)
    series = report.pound_series(records, book, since)
    champion = book.accounts.get(report.ENGINE)
    trades = champion.trades if champion else 0
    if champion and since is not None:
        earlier = replay([r for r in records if r.asof < since], calendar)
        if report.ENGINE in earlier.accounts:
            trades -= earlier.accounts[report.ENGINE].trades
    comparisons: dict[str, Comparison] = {}
    points: tuple[Point, ...] = ()
    days = 0
    if series is not None:
        days = len(series.engine)
        comparisons = {c.key: c for c in (
            _compare("cash", "Cash at Bank Rate", series.engine, series.cash),
            _compare("fund", "S&P 500 fund", series.engine, series.fund),
            _compare("mix", f"{series.fund_weight:.0%} fund, rest cash (same risk)",
                     series.engine, series.mix))}
        points = _points(series)
    status, headline, detail = _verdict(days, trades, comparisons)
    seen = [d for d in book.days if d >= first]
    return Scorecard(
        status, headline, detail, days, trades,
        report.missed_sessions(seen, calendar),
        sum(1 for d in book.late if d >= first),
        True, first, last, tuple(sorted({r.source for r in counted if r.source})),
        comparisons, points)
