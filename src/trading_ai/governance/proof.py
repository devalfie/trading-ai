"""
Proof before real money.

Real money stays locked until the engine's **forward paper record** (orders
written down before the outcome, ``research/forward``) shows that it beat, in
pounds and after costs, both cash at UK Bank Rate and an S&P 500 fund plus that
cash with the same worst fall, by more than luck would explain. Idle cash earns
interest on both sides (a T-bill fund's return on the engine's, less costs).

The bar is written here in code, on purpose: no setting, environment variable,
YAML key or command-line flag can lower it. Anything missing, unreadable or too
short counts as a fail.

Used in two places:

* :func:`lock_live_account`, at start-up and before every order that would open
  or add to a position on a real account (``brokers/alpaca.py``);
* the promotion gate into a live stage (``governance/service.py``).

``python -m trading_ai.governance.proof [AAPL,MSFT]`` prints the current answer.
"""

from __future__ import annotations

import os
import sys
import time as clock
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

from loguru import logger
from sqlalchemy.engine import Engine

MIN_DAYS = 252              # a full year of trading days
MIN_TRADES = 20
MAX_GAP_SHARE = 0.05        # sessions with no usable record
MAX_AGE_DAYS = 7            # newest record
MAX_RATE_GAP_SHARE = 0.05   # days without a pound rate or a Bank Rate
REAL_SOURCES = frozenset({"yfinance", "alpaca"})
ARM = "champion"
RECHECK_SECONDS = 900.0


@dataclass(frozen=True)
class Check:
    key: str
    passed: bool
    message: str            # one plain sentence, written for a non-expert


@dataclass(frozen=True)
class Verdict:
    checks: tuple[Check, ...]

    @property
    def passed(self) -> bool:
        return bool(self.checks) and all(c.passed for c in self.checks)

    @property
    def reasons(self) -> list[str]:
        return [c.message for c in self.checks if not c.passed]

    def summary(self) -> str:
        if self.passed:
            return "Proof for real money: passed every check."
        lines = [f"- {r}" for r in self.reasons] or ["- Nothing could be checked."]
        return "\n".join(["Real money is locked, because:", *lines])


def _failed(key: str, message: str) -> Verdict:
    return Verdict((Check(key, False, message),))


def assess(db: Engine | None, *, symbols: Sequence[str] | None = None,
           timeframe: str | None = None, allow_short: bool = False,
           now: datetime | None = None) -> Verdict:
    """
    Judge the forward record in ``db``. ``symbols`` and ``timeframe``, when
    given, are what the caller is about to trade: evidence about something else
    does not count. Never raises.
    """
    if db is None:
        return _failed("database", "The trade database is switched off, so there is no "
                                   "record of how the engine has done.")
    try:
        return _assess(db, symbols, timeframe, allow_short, now or datetime.now(UTC))
    except Exception as exc:  # noqa: BLE001 - an unreadable record is a fail, not a crash
        logger.error(f"proof: cannot read the forward record: {exc}")
        return _failed("unreadable", "The forward record could not be read, so nothing "
                                     f"is proven ({type(exc).__name__}).")


def _assess(db: Engine, symbols: Sequence[str] | None, timeframe: str | None,
            allow_short: bool, now: datetime) -> Verdict:
    from trading_ai.funding.store import FundingStore
    from trading_ai.research.arena.candidates import BUILTINS
    from trading_ai.research.forward.book import ACTION, Book, next_open, replay
    from trading_ai.research.forward.recorder import UK_BANK_RATE_PERCENT, load_records
    from trading_ai.research.forward.report import dollar_yardstick, pound_yardsticks
    from trading_ai.runtime.calendar import MarketCalendar
    from trading_ai.storage.chain import verify_audit_log

    if not verify_audit_log(db).ok:
        return _failed("chain", "The record has been altered or damaged (its audit chain "
                                "does not add up).")
    records = load_records(db)
    if not records:
        return _failed("record", "No forward paper record yet. The engine has to trade on "
                                 f"paper, written down day by day, for {MIN_DAYS} trading days.")

    # Only the unbroken run of days on the engine set-up in use now counts.
    current = BUILTINS[ARM].config_hash()
    start = len(records)
    while start and records[start - 1].arms.get(ARM, {}).get("config") == current:
        start -= 1
    if start == len(records):
        return _failed("setup", "The strategy settings changed after the newest record, so "
                                "there is no evidence yet for the engine as it is now.")
    since = records[start].asof
    counted = records[start:]

    calendar = MarketCalendar()
    full = replay(records, calendar)
    accounts = {
        name: replace(acct, curve=[(d, v) for d, v in acct.curve if d >= since])
        for name, acct in full.accounts.items()
    }
    days = [d for d, _ in accounts[ARM].curve] if ARM in accounts else []
    checks: list[Check] = []

    def check(key: str, ok: bool, good: str, bad: str) -> None:
        checks.append(Check(key, ok, good if ok else bad))

    sources = {r.source for r in counted}
    check("prices", sources <= REAL_SOURCES, "Real market prices.",
          "Some of the record was made with prices that are not from a real market feed.")

    newest = records[-1].asof
    age = (now.date() - newest).days
    check("fresh", 0 <= age <= MAX_AGE_DAYS, "The record is up to date.",
          f"The newest record is from {newest.isoformat()}. It must be no older than "
          f"{MAX_AGE_DAYS} days.")

    returns = max(len(days) - 1, 0)
    check("length", returns >= MIN_DAYS, f"{returns} trading days on record.",
          f"Only {returns} of the {MIN_DAYS} trading days needed (about a year).")

    expected = _sessions_between(calendar, since, newest)
    on_time = {r.asof for r in counted if r.written_at < next_open(calendar, r.asof)}
    missing = len(expected - on_time)
    check("gaps", missing <= MAX_GAP_SHARE * max(len(expected), 1),
          "No significant holes in the record.",
          f"{missing} market days are missing or were written too late. At most "
          f"{MAX_GAP_SHARE:.0%} may be.")

    trades = sum(len(r.arms.get(ARM, {}).get("orders", [])) for r in counted if r.asof in on_time)
    check("trades", trades >= MIN_TRADES, f"{trades} trades on record.",
          f"Only {trades} of the {MIN_TRADES} trades needed, too few to judge.")

    entries = FundingStore(db).audit_entries(limit=100_000, action_prefix=ACTION)
    traded = {tuple(e["detail"].get("symbols", ())) for e in entries
              if date.fromisoformat(e["target"]) >= since}
    wanted = tuple(sorted(s.upper() for s in symbols)) if symbols is not None else None
    check("symbols", len(traded) == 1 and (wanted is None or traded == {wanted}),
          "The record covers the same shares.",
          "The record is for different shares (or a changing list) from the ones about "
          "to be traded.")
    check("timeframe", timeframe in (None, "1d"), "Same daily timeframe as the record.",
          f"The record is of daily trading, so it says nothing about {timeframe} trading.")
    check("shorting", not allow_short, "No short selling.",
          "Short selling is switched on, and the record never sold short.")

    rated = sum(1 for r in counted if r.gbpusd and r.uk_rate is not None)
    check("pounds", rated >= (1 - MAX_RATE_GAP_SHARE) * len(counted),
          "Pound rates on record.",
          "Too many days have no pound exchange rate, so returns in pounds can't be trusted.")

    # A Bank Rate below the built-in figure would make cash easier to beat, and it
    # comes from a setting, so it is never counted lower.
    floor = UK_BANK_RATE_PERCENT / 100
    judged = [replace(r, uk_rate=max(r.uk_rate, floor)) if r.uk_rate is not None else r
              for r in counted]
    book = Book(accounts=accounts, days=days)
    yardsticks = pound_yardsticks(judged, book)
    for index, (key, name) in enumerate((
            ("cash", "cash in a UK account at Bank Rate"),
            ("mix", "an S&P 500 fund plus cash with the same worst fall"))):
        if len(yardsticks) != 2:
            check(key, False, "", f"Not enough data to compare with {name}.")
            continue
        y = yardsticks[index]
        figures = (f"(engine {y.engine:+.1%} with interest on its idle cash, other "
                   f"{y.other:+.1%}, in pounds after costs)")
        clear = _clearly_ahead(y)
        if y.engine <= y.other:
            why = f"The engine has not beaten {name} {figures}."
        else:
            why = (f"The engine is ahead of {name} {figures}, but not by enough, or not "
                   "for long enough, to rule out luck.")
        check(key, clear, f"Beat {name} {figures}.", why)

    # The account is in dollars, and its idle dollars earn interest: neither a
    # falling pound nor a higher US rate may pass for skill. With T-bills on both
    # sides what is left is the trading, and that has to be more than luck too.
    usd = dollar_yardstick(book)
    ahead = usd is not None and usd.engine > usd.other
    check("dollars", usd is not None and _clearly_ahead(usd),
          "Also ahead of US T-bills in dollars, so it is not just the exchange rate or interest.",
          "In dollars the engine is ahead of US T-bills, but not by enough, or not for long "
          "enough, to rule out luck." if ahead else
          "In dollars the engine has not beaten US T-bills, so any gain in pounds may be "
          "only the exchange rate.")
    return Verdict(tuple(checks))


def _clearly_ahead(y: Any) -> bool:
    """Ahead over a year or more, with the whole 95% interval of the gap above zero."""
    return bool(y.days >= MIN_DAYS and y.gap_ci is not None and y.gap_ci[0] > 0
                and y.engine > y.other)


def _sessions_between(calendar: Any, first: date, last: date) -> set[date]:
    out: set[date] = set()
    day = first
    while day <= last:
        noon = datetime(day.year, day.month, day.day, 17, tzinfo=UTC)
        if calendar.session_at(noon) is not None:
            out.add(day)
        day += timedelta(days=1)
    return out


# ── the start-up lock ───────────────────────────────────────
def unapproved_strategies(db: Engine) -> list[str]:
    """
    Strategies that would trade real money without both being approved for a live
    stage and being set ``live`` in the yaml. The forward record trades the yaml
    modes, so one promoted from ``shadow`` was never part of the evidence.
    """
    from trading_ai.governance.store import GovernanceStore
    from trading_ai.strategies.base import StrategyMode
    from trading_ai.strategies.registry import DEFAULT_CONFIG_PATH, default_registry

    path = os.environ.get("TRADING_AI_STRATEGIES_FILE") or DEFAULT_CONFIG_PATH
    store = GovernanceStore(db)
    store.create_tables()
    out = []
    for spec in default_registry().load(path):
        if not spec.enabled:
            continue
        state = store.state(spec.id)
        approved = state is not None and state.stage.is_live
        if approved != (spec.mode is StrategyMode.LIVE):
            out.append(spec.id)
    return out


def live_verdict(db: Engine | None, *, symbols: Sequence[str], timeframe: str,
                 allow_short: bool = False) -> Verdict:
    """:func:`assess` plus the check that what is approved is what was proven."""
    verdict = assess(db, symbols=symbols, timeframe=timeframe, allow_short=allow_short)
    return _with_approval(verdict, db)


def _with_approval(verdict: Verdict, db: Engine | None) -> Verdict:
    if db is None:
        return verdict
    try:
        waiting = unapproved_strategies(db)
        approval = Check("approval", not waiting, "Approved for real money on the phone."
                         if not waiting else
                         "These need both a phone approval for real money and `mode: live` in "
                         f"the strategy settings, or neither: {', '.join(waiting)}.")
    except Exception as exc:  # noqa: BLE001
        approval = Check("approval", False, "The strategy settings or approvals could not be "
                                            f"read ({type(exc).__name__}).")
    return Verdict((*verdict.checks, approval))


def _cached(evaluate: Callable[[], Verdict],
            seconds: float = RECHECK_SECONDS) -> Callable[[], Verdict]:
    last: list[tuple[float, Verdict]] = []

    def get() -> Verdict:
        if not last or clock.monotonic() - last[0][0] >= seconds:
            last[:] = [(clock.monotonic(), evaluate())]
        return last[0][1]

    return get


def lock_live_account(broker: Any, *, db_url: str | None, no_db: bool, symbols: Sequence[str],
                      timeframe: str, allow_short: bool,
                      alert: Callable[[str], None] | None = None) -> str | None:
    """
    Tie a real-money broker to the proof. Returns why the engine must not start,
    or None if it may.

    Without proof the broker refuses every order that would open or add to a
    position. The engine still starts when the account already holds something,
    so stops keep being watched and it can be sold.
    """
    db = None
    if not no_db:
        try:
            from trading_ai.storage.store import TradingStore
            db = TradingStore(db_url).engine
        except Exception as exc:  # noqa: BLE001
            logger.error(f"proof: cannot open the trade database: {exc}")
    evidence = _cached(lambda: assess(db, symbols=symbols, timeframe=timeframe,
                                      allow_short=allow_short))

    def proof() -> Verdict:      # approvals can change from the phone: never cached
        return _with_approval(evidence(), db)

    broker.require_live_proof(proof)
    verdict = proof()
    if verdict.passed:
        return None
    try:
        holding = bool(broker.get_positions())
    except Exception as exc:  # noqa: BLE001 - unknown: start locked rather than abandon stops
        logger.error(f"proof: cannot read positions: {exc}")
        holding = True
    if not holding:
        return verdict.summary()
    message = ("The account holds positions, so the engine is starting in sell-only mode: "
               f"it can protect and close them but cannot buy.\n{verdict.summary()}")
    logger.warning(message)
    if alert is not None:
        alert(message)
    return None


def main() -> int:
    from trading_ai.settings import bootstrap
    from trading_ai.storage.store import TradingStore

    bootstrap()
    logger.remove()
    symbols = (sys.argv[1] if len(sys.argv) > 1 else "AAPL,MSFT").split(",")
    verdict = live_verdict(TradingStore(None).engine,
                           symbols=[s.strip() for s in symbols if s.strip()], timeframe="1d")
    print(verdict.summary())
    return 0 if verdict.passed else 1


if __name__ == "__main__":
    sys.exit(main())
