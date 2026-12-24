"""Replay the logged records into one virtual account per arm. Pure: no I/O.

An order is a target share of equity for one symbol. It fills at the open of the
first bar after the day it was written for. Symbols without an order are held
(shares unchanged). Every account starts at 1.0.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from trading_ai.runtime.calendar import MarketCalendar

ACTION = "forward.day"


@dataclass(frozen=True)
class DayRecord:
    """One audit row."""

    asof: date
    written_at: datetime                     # aware UTC, covered by the row's hash
    arms: dict[str, dict[str, Any]]          # name -> {orders, cost_bps, config, ...}
    bars: dict[str, list[list[Any]]]         # symbol -> [date, prev_close, open, close]
    source: str = ""
    shortlist: tuple[str, ...] = ()          # the market scan's picks known that day
    pool: tuple[str, ...] = ()               # names the random pickers may draw from
    seed: int = 0
    gbpusd: float | None = None              # dollars per pound at this close
    uk_rate: float | None = None             # Bank Rate then, a fraction a year
    # Lists on trial: name -> {day, total, weights, ...}. Never replayed into accounts.
    trials: dict[str, dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def from_entry(cls, entry: dict[str, Any]) -> DayRecord:
        d = entry["detail"]
        return cls(date.fromisoformat(entry["target"]), entry["at"], d["arms"], d["bars"],
                   d.get("source", ""), tuple(d.get("shortlist", ())),
                   tuple(d.get("pool", ())), int(d.get("seed", 0)),
                   d.get("gbpusd"), d.get("uk_rate"), d.get("trials", {}))


@dataclass
class Account:
    cash: float = 1.0
    holdings: dict[str, float] = field(default_factory=dict)     # symbol -> value
    pending: dict[str, float] = field(default_factory=dict)      # symbol -> target weight
    cost_bps: float = 0.0
    curve: list[tuple[date, float]] = field(default_factory=list)
    trades: int = 0
    invested: list[float] = field(default_factory=list)  # share of equity held, daily
    expired: int = 0                         # orders with no next bar to fill on
    configs: list[str] = field(default_factory=list)

    @property
    def equity(self) -> float:
        return self.cash + sum(self.holdings.values())

    def fill(self, opened: set[str]) -> None:
        """Fill pending orders at this open: sells first, buys only with cash."""
        equity, fee = self.equity, self.cost_bps / 10_000
        trades = {s: w * equity - self.holdings.get(s, 0.0)
                  for s, w in self.pending.items() if s in opened}
        self.expired += len(self.pending) - len(trades)
        for sym, amount in sorted(trades.items(), key=lambda kv: kv[1]):
            if amount > 0:                   # no margin
                amount = min(amount, max(self.cash, 0.0) / (1 + fee))
            if abs(amount) < 1e-12:
                continue
            self.cash -= amount + abs(amount) * fee
            self.holdings[sym] = self.holdings.get(sym, 0.0) + amount
            if abs(self.holdings[sym]) < 1e-9:
                del self.holdings[sym]
            self.trades += 1
        self.pending = {}


@dataclass
class Book:
    accounts: dict[str, Account] = field(default_factory=dict)
    days: list[date] = field(default_factory=list)          # asof dates accepted
    late: list[date] = field(default_factory=list)          # written after the next open
    duplicates: int = 0
    sources: set[str] = field(default_factory=set)


def next_open(calendar: MarketCalendar, asof: date) -> datetime:
    """Open of the first NYSE session after ``asof``: the deadline for its record."""
    noon = datetime.combine(asof + timedelta(days=1), time(17), tzinfo=UTC)
    return calendar.sessions_from(noon)[0].open


def replay(records: Iterable[DayRecord], calendar: MarketCalendar,
           each: Callable[[DayRecord, Book], None] | None = None) -> Book:
    """``records`` in the order they were written. ``each`` is called after every
    record that counts, with the book as it stands at that day's close."""
    book = Book()
    for rec in records:
        if book.days and rec.asof <= book.days[-1]:
            book.duplicates += 1             # the first record of a day wins
            continue
        previous = book.days[-1] if book.days else None
        book.days.append(rec.asof)
        book.sources.add(rec.source)
        by_day: dict[date, dict[str, tuple[float, float, float]]] = {}
        for sym, rows in rec.bars.items():
            for day, prev_close, opened, close in rows:
                by_day.setdefault(date.fromisoformat(day), {})[sym] = (prev_close, opened, close)
        for day in sorted(by_day):
            if previous is None or not previous < day <= rec.asof:
                continue
            bars = by_day[day]
            for acct in book.accounts.values():
                for sym in acct.holdings:
                    if sym in bars:
                        acct.holdings[sym] *= bars[sym][1] / bars[sym][0]     # overnight
                acct.fill(set(bars))
                for sym in acct.holdings:
                    if sym in bars:
                        acct.holdings[sym] *= bars[sym][2] / bars[sym][1]     # session
                acct.curve.append((day, acct.equity))
                acct.invested.append(sum(map(abs, acct.holdings.values())) / acct.equity)
        late = rec.written_at >= next_open(calendar, rec.asof)
        if late:
            book.late.append(rec.asof)
        for name, arm in rec.arms.items():
            if name not in book.accounts:
                book.accounts[name] = Account(curve=[(rec.asof, 1.0)])
            acct = book.accounts[name]
            acct.cost_bps = float(arm.get("cost_bps", 0.0))
            config = str(arm.get("config", ""))
            if config and (not acct.configs or acct.configs[-1] != config):
                acct.configs.append(config)
            if not late:
                acct.pending = {o["symbol"]: float(o["weight"]) for o in arm.get("orders", [])}
        if each is not None:
            each(rec, book)
    return book
