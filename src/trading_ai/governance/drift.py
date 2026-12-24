"""
Did the paper account do what the tested engine would have done?

The forward record (``research/forward``) replays the tested engine on each
day's real prices. This sets the paper account beside it, market day by market
day: what each holds at the close, and what each made that day, both valued at
the record's own closing prices.

Small gaps are normal, because the two never fill at quite the same price. A
**drift** is a gap prices cannot explain: one holds a share the other does not,
the sizes are far apart, or the day's results are.

* :func:`check_and_alert` runs after each day's record and sends one plain phone
  alert per run of drifting days.
* :func:`tracking` feeds the promotion gate. Missing days, an account that can't
  be compared, or drift all give no number, and the gate fails without one.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from loguru import logger
from sqlalchemy import select
from sqlalchemy.engine import Engine

HELD = 0.02              # a share of equity that counts as "holding" a name
ABSENT = 0.005
WEIGHT_GAP = 0.05        # same name, sizes this far apart (share of equity)
RETURN_GAP = 0.01        # one day's results this far apart
MIN_MATCHED = 20         # compared days before the gate gets a number
MIN_COVERAGE = 0.90      # of the market days in the period
MAX_DRIFT_SHARE = 0.05
ALERT_AFTER = 2          # drifting days in a row: one can be timing
ALERT_ACTION = "drift.alert"
ARM = "champion"


@dataclass(frozen=True)
class Day:
    day: date
    paper: float                     # the day's return
    tested: float
    problems: tuple[str, ...] = ()   # plain sentences; empty = as expected


def compare(db: Engine, book: str) -> list[Day]:
    """Every market day that both the record and the paper account cover."""
    from trading_ai.research.arena.candidates import BUILTINS
    from trading_ai.research.forward.book import replay
    from trading_ai.research.forward.recorder import load_records
    from trading_ai.runtime.calendar import MarketCalendar

    records = load_records(db)
    if not records:
        return []
    current = BUILTINS[ARM].config_hash()

    # One pass over the record, noting the tested engine and the closes at each day.
    tested_at: dict[date, tuple[float, dict[str, float]]] = {}
    closes_at: dict[date, dict[str, float]] = {}
    latest: dict[str, float] = {}

    def note(rec: Any, book_: Any) -> None:
        latest.update({s: rows[-1][3] for s, rows in rec.bars.items() if rows})
        closes_at[rec.asof] = dict(latest)
        account = book_.accounts.get(ARM)
        if account is not None and account.curve and account.curve[-1][0] == rec.asof:
            tested_at[rec.asof] = (account.curve[-1][1],
                                   {s: v / account.equity for s, v in account.holdings.items()})

    late = set(replay(records, MarketCalendar(), note).late)
    counted = [r for r in records if r.asof in closes_at]   # the first record of a day wins
    paper = _Paper.load(db, book)
    stops = _stops(db, book)

    out: list[Day] = []
    for i in range(1, len(counted)):
        before, today = counted[i - 1], counted[i]
        if before.asof in late or today.arms.get(ARM, {}).get("config") != current \
                or before.arms.get(ARM, {}).get("config") != current:
            continue
        if _stopped(stops, before.asof, today.asof):
            continue        # the owner paused or used the kill switch: not the engine's doing
        now_value = paper.value(today.asof, closes_at[today.asof])
        then_value = paper.value(before.asof, closes_at[before.asof])
        expected = tested_at.get(today.asof)
        if now_value is None or then_value is None or expected is None \
                or before.asof not in tested_at or paper.moved_cash(before.asof, today.asof):
            continue
        equity, weights = now_value
        value, wanted = expected
        # Both over the same span: a day missing from the record makes it two days.
        tested = value / tested_at[before.asof][0] - 1
        made = (equity - paper.income_on(before.asof, today.asof)) / then_value[0] - 1
        problems = _problems(weights, wanted, made, tested)
        # The engine trades just before the close; the replay fills at the next
        # open. So the account may rightly be one day ahead of the test.
        if problems and i + 1 < len(counted) and today.asof not in late:
            ahead = tested_at.get(counted[i + 1].asof)
            if ahead is not None and not _problems(weights, ahead[1], made, tested):
                problems = ()
        out.append(Day(today.asof, made, tested, problems))
    return out


def _stops(db: Engine, book: str) -> list[tuple[date, bool]]:
    """(day, stopped) each time this book's pause or kill state changed, oldest first."""
    from trading_ai.funding.store import FundingStore
    from trading_ai.storage.engine_state import STATE_ACTION

    entries = FundingStore(db).audit_entries(100_000, STATE_ACTION)
    return [(e["at"].date(), bool(e["detail"].get("paused") or e["detail"].get("halted")))
            for e in reversed(entries) if e["target"] == book]


def _stopped(stops: list[tuple[date, bool]], after: date, upto: date) -> bool:
    """Whether trading was stopped at any time from ``after`` to ``upto``."""
    on_entry = next((stopped for day, stopped in reversed(stops) if day < after), False)
    return on_entry or any(stopped for day, stopped in stops if after <= day <= upto)


def _problems(paper: Mapping[str, float], tested: Mapping[str, float],
              made: float, expected: float) -> tuple[str, ...]:
    out = []
    for sym in sorted(set(paper) | set(tested)):
        have, want = paper.get(sym, 0.0), tested.get(sym, 0.0)
        if abs(want) >= HELD and abs(have) < ABSENT:
            out.append(f"the tested engine holds {sym} ({want:.0%}) and the account does not")
        elif abs(have) >= HELD and abs(want) < ABSENT:
            out.append(f"the account holds {sym} ({have:.0%}) and the tested engine does not")
        elif abs(have - want) > WEIGHT_GAP:
            out.append(f"{sym} is {have:.0%} of the account but {want:.0%} in the test")
    if abs(made - expected) > RETURN_GAP:
        out.append(f"the day's result was {made:+.1%} in the account and {expected:+.1%} in the test")
    return tuple(out)


class _Paper:
    """The paper account's stored balances and fills for one book."""

    def __init__(self, cash: dict[date, tuple[datetime, float]], fills: list[Any],
                 income: list[tuple[datetime, float]], transfers: list[date]) -> None:
        self.cash, self.fills, self.income, self.transfers = cash, fills, income, transfers

    @classmethod
    def load(cls, db: Engine, book: str) -> _Paper:
        from trading_ai.funding.store import FundingStore
        from trading_ai.governance.ledger import load_fills
        from trading_ai.storage import schema as s

        snaps, paid = s.balance_snapshots, s.income
        cash: dict[date, tuple[datetime, float]] = {}
        with db.connect() as conn:
            for row in conn.execute(select(snaps.c.timestamp, snaps.c.cash)
                                    .where(snaps.c.book == book).order_by(snaps.c.id)):
                cash[row.timestamp.date()] = (_aware(row.timestamp), float(row.cash))
            income = [(_aware(r.timestamp), float(r.amount)) for r in conn.execute(
                select(paid.c.timestamp, paid.c.amount).where(paid.c.book == book))]
        try:
            transfers = [t.updated_at.date() for t in
                         FundingStore(db, book=book).list_transfers(limit=10_000)]
        except Exception:  # noqa: BLE001 - no funding tables yet: no transfers
            transfers = []
        return cls(cash, load_fills(db, book), income, transfers)

    def value(self, day: date, closes: Mapping[str, float]) -> tuple[float, dict[str, float]] | None:
        """Equity and weights at ``day``'s close, or None if the engine didn't run that day."""
        if day not in self.cash:
            return None
        seen, cash = self.cash[day]
        held: dict[str, float] = {}
        last: dict[str, float] = {}
        for f in self.fills:
            if f.timestamp.date() > day:
                break
            held[f.symbol] = held.get(f.symbol, 0.0) + float(f.signed_qty)
            last[f.symbol] = float(f.price)
            if f.timestamp > seen and not f.split:      # filled after the last balance
                cash -= float(f.signed_qty) * float(f.price) + float(f.commission)
        values = {sym: qty * closes.get(sym, last[sym])
                  for sym, qty in held.items() if abs(qty) > 1e-9}
        equity = cash + sum(values.values())
        if equity <= 0:
            return None
        return equity, {sym: v / equity for sym, v in values.items()}

    def moved_cash(self, after: date, upto: date) -> bool:
        return any(after < d <= upto for d in self.transfers)

    def income_on(self, after: date, upto: date) -> float:
        return sum(a for t, a in self.income if after < t.date() <= upto)


def _aware(ts: datetime) -> datetime:
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


# ── the gate ────────────────────────────────────────────────
def trading_alone(strategy_id: str) -> bool:
    """The account can only be compared when this one strategy trades all of it."""
    from trading_ai.strategies.base import StrategyMode
    from trading_ai.strategies.registry import DEFAULT_CONFIG_PATH, default_registry

    path = os.environ.get("TRADING_AI_STRATEGIES_FILE") or DEFAULT_CONFIG_PATH
    trading = [s for s in default_registry().load(path)
               if s.enabled and s.mode is not StrategyMode.SHADOW]
    return [s.id for s in trading] == [strategy_id] and trading[0].capital_budget == 1.0


@dataclass(frozen=True)
class Tracking:
    """What the comparison found. The gate and demotion read it differently: a gate
    needs complete, undrifted evidence, demotion acts on whatever bad news there is."""

    days: Mapping[date, tuple[float, float]] = field(default_factory=dict)   # (paper, tested)
    drifted: int = 0
    why_not: str | None = None          # why the gate gets no number

    @property
    def drifting(self) -> str | None:
        """Said when enough compared days show drift to act on."""
        if len(self.days) < MIN_MATCHED or self.drifted <= MAX_DRIFT_SHARE * len(self.days):
            return None
        return (f"The account drifted from the test on {self.drifted} of "
                f"{len(self.days)} days.")


def tracking(db: Engine, book: str, strategy_id: str, since: datetime,
             now: datetime) -> Tracking:
    try:
        if not trading_alone(strategy_id):
            return Tracking(why_not="Only a strategy trading the whole account alone can be "
                                    "compared.")
        days = [d for d in compare(db, book) if since.date() < d.day <= now.date()]
        expected = _market_days(since.date() + timedelta(days=1), now.date() - timedelta(days=1))
    except Exception as exc:  # noqa: BLE001 - unknown is not a pass
        logger.error(f"drift: cannot compare {strategy_id}: {exc}")
        return Tracking(why_not="The paper account could not be compared with the test.")
    found = Tracking({d.day: (d.paper, d.tested) for d in days},
                     sum(bool(d.problems) for d in days))
    why = None
    if len(days) < MIN_MATCHED:
        why = f"Only {len(days)} of the {MIN_MATCHED} days needed have been compared."
    elif len(days) < MIN_COVERAGE * expected:
        why = (f"Only {len(days)} of {expected} market days could be compared; "
               "the engine or the record was not running on the rest.")
    return replace(found, why_not=why or found.drifting)


def _market_days(first: date, last: date) -> int:
    from trading_ai.runtime.calendar import MarketCalendar

    calendar, count, day = MarketCalendar(), 0, first
    while day <= last:
        count += calendar.session_at(datetime.combine(day, time(17), tzinfo=UTC)) is not None
        day += timedelta(days=1)
    return count


# ── the alert ───────────────────────────────────────────────
def latest_book(db: Engine, mode: str) -> str | None:
    """The book most recently saved by a ``paper`` or ``live`` run."""
    from trading_ai.storage import schema as s
    snaps, runs = s.balance_snapshots, s.runs
    query = (select(snaps.c.book).join(runs, runs.c.run_id == snaps.c.run_id)
             .where(runs.c.mode == mode).order_by(snaps.c.id.desc()).limit(1))
    with db.connect() as conn:
        row = conn.execute(query).first()
    return str(row.book) if row else None


def check_and_alert(db: Engine, notify: Callable[[str, str], Any]) -> str | None:
    """
    Alert when the newest compared days of the paper or the live account all
    drifted. Returns what was sent, or None. One alert per run of drifting days.
    """
    sent = []
    for mode in ("live", "paper"):
        book = latest_book(db, mode)
        message = _alert_for(db, book, mode, notify) if book else None
        if message:
            sent.append(message)
    return "\n".join(sent) or None


def _alert_for(db: Engine, book: str, mode: str,
               notify: Callable[[str, str], Any]) -> str | None:
    from trading_ai.funding.store import FundingStore

    streak: list[Day] = []
    for day in reversed(compare(db, book)):
        if not day.problems:
            break
        streak.insert(0, day)
    if len(streak) < ALERT_AFTER:
        return None
    store, target = FundingStore(db), f"{book}:{streak[0].day.isoformat()}"
    if any(e["target"] == target for e in store.audit_entries(1000, ALERT_ACTION)):
        return None
    name = "real-money" if mode == "live" else "paper"
    message = (f"Since {streak[0].day:%d %b} the {name} account has not done what the tested "
               f"engine would: {'; '.join(streak[-1].problems[:3])}. Price differences do not "
               "explain this.")
    logger.warning(message)
    title = f"{name.capitalize()} trading has drifted from the test"
    if notify(title, message) is False:
        return None                 # not delivered: try again after the next record
    store.audit("engine", ALERT_ACTION, "ok", target=target, problems=list(streak[-1].problems))
    return message
