"""
trading_ai.storage.accounts
===========================
Several accounts ("books") side by side, plus one consolidated view.

A *book* is one account's history in the database: ``alpaca:<account id>``
for a real broker account, ``paper:<name>`` for a saved paper account, and
``run:<uuid>`` for a throwaway paper run. Running the Alpaca paper engine and
the Alpaca live engine against the same database gives two books; this
module reads them back together for the phone:

* :meth:`AccountsReader.books` lists every book with its latest balance.
* :meth:`AccountsReader.consolidated` adds them up, per currency (a USD and a
  GBP account are never summed into one meaningless number).
* :meth:`AccountsReader.consolidated_balances` builds one equity curve from
  all books, carrying each book's last known balance forward, so a book that
  snapshots less often doesn't make the total jump up and down.
* :meth:`AccountsReader.consolidated_flows` gives the cash flows of the whole
  set: every book's deposits and withdrawals, plus each book's *starting*
  equity when it joins the curve after the start, so a newly added account
  counts as money in, not as profit.

Read-only: nothing here writes to the database. The special book name
``all`` (:data:`CONSOLIDATED`) means "every listed book together".

Throwaway ``run:`` books are left out by default; they are one-off paper runs
that restart from scratch, and summing them with real accounts would be
wrong. Pass ``include_runs=True`` to see them.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import desc, func, select

from trading_ai.analytics.performance import Flow
from trading_ai.storage import schema as s
from trading_ai.storage.store import TradingStore, utc

CONSOLIDATED = "all"
RUN_PREFIX = "run:"
DEFAULT_STALE_SECONDS = 15 * 60


class UnknownBookError(LookupError):
    """The requested book has no history in this database (or is hidden)."""

    def __init__(self, book: str) -> None:
        self.book = book
        super().__init__(f"unknown book {book!r}")


@dataclass(frozen=True)
class BookSummary:
    """One account as the phone's account switcher shows it."""

    book: str
    label: str
    broker: str
    mode: str                     # paper | live (from the latest run; "unknown" if none)
    currency: str
    equity: float | None          # None until the first balance snapshot
    cash: float | None
    buying_power: float | None
    unrealised_pnl: float | None
    open_positions: int
    updated_at: datetime | None   # time of the latest balance snapshot
    running: bool                 # latest run has not stopped
    stale: bool                   # no snapshot within the staleness window

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def default_label(book: str, broker: str, mode: str) -> str:
    """``alpaca:PA3X…`` → "Alpaca paper", ``paper:main`` → "Paper (main)"."""
    kind, _, name = book.partition(":")
    if kind == "paper":
        return f"Paper ({name})" if name else "Paper"
    if kind == "run":
        return f"Paper run {name[:8]}"
    nice = (broker or kind or book).capitalize()
    return f"{nice} {mode}" if mode in ("paper", "live") else nice


class AccountsReader:
    """
    Read every book in one database.

    Parameters
    ----------
    store         : the ``TradingStore`` the engines write to
    include_runs  : also list throwaway ``run:`` books
    labels        : optional display names, ``{book: "ISA"}``
    stale_seconds : a book with no snapshot this recent is flagged ``stale``
    funding_engine: SQLAlchemy engine holding the funding tables, if funding is
                    set up (usually ``store.engine``); enables per-book flows
    """

    def __init__(self, store: TradingStore, *, include_runs: bool = False,
                 labels: dict[str, str] | None = None,
                 stale_seconds: float = DEFAULT_STALE_SECONDS,
                 funding_engine: Any = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.store = store
        self.include_runs = include_runs
        self.labels = dict(labels or {})
        self.stale_seconds = stale_seconds
        self.funding_engine = funding_engine
        self._clock = clock

    # ── listing ─────────────────────────────────────────────

    def book_names(self, also: Iterable[str] = ()) -> list[str]:
        """
        Every visible book that has a run or a balance snapshot, sorted.
        Books named in ``also`` are listed even if hidden (the engine's own
        ``run:`` book), as long as they have history.
        """
        extra = set(also)
        with self.store.engine.connect() as conn:
            names = set(conn.execute(select(s.runs.c.book).distinct()).scalars())
            names |= set(conn.execute(select(s.balance_snapshots.c.book).distinct()).scalars())
        return sorted(b for b in names if self.visible(b) or b in extra)

    def visible(self, book: str) -> bool:
        return self.include_runs or not book.startswith(RUN_PREFIX)

    def has_book(self, book: str) -> bool:
        return book in self.book_names()

    def resolve(self, book: str | None, default: str | None) -> str | None:
        """
        Turn a ``?book=`` value into a book to read.

        ``None`` or empty → ``default`` (the engine's own book). ``all`` is
        returned as is. Anything else must be a listed book, otherwise
        :class:`UnknownBookError` (the API turns it into a 404, so a typo
        never silently shows another account or an empty one).
        """
        if not book:
            return default
        if book == CONSOLIDATED:
            return CONSOLIDATED
        if book == default or self.has_book(book):
            return book
        raise UnknownBookError(book)

    def books(self, also: Iterable[str] = ()) -> list[BookSummary]:
        names = self.book_names(also)
        if not names:
            return []
        with self.store.engine.connect() as conn:
            latest_run = self._latest_runs(conn, names)
            latest_bal = self._latest_balances(conn, names)
            pos_counts = dict(conn.execute(
                select(s.positions.c.book, func.count())
                .where(s.positions.c.book.in_(names))
                .group_by(s.positions.c.book)).all())
        now = self._clock()
        out = []
        for b in names:
            run = latest_run.get(b, {})
            bal = latest_bal.get(b)
            broker = (bal or {}).get("broker") or run.get("broker") or b.partition(":")[0]
            mode = run.get("mode") or "unknown"
            updated = utc(bal["timestamp"]) if bal else None
            out.append(BookSummary(
                book=b,
                label=self.labels.get(b) or default_label(b, broker, mode),
                broker=broker,
                mode=mode,
                currency=(bal or {}).get("currency") or "USD",
                equity=_f(bal, "equity"),
                cash=_f(bal, "cash"),
                buying_power=_f(bal, "buying_power"),
                unrealised_pnl=_f(bal, "unrealised_pnl"),
                open_positions=int(pos_counts.get(b, 0)),
                updated_at=updated,
                running=bool(run) and run.get("stopped_at") is None,
                stale=updated is None or now - updated.timestamp() > self.stale_seconds,
            ))
        return out

    @staticmethod
    def _latest_runs(conn: Any, names: Sequence[str]) -> dict[str, dict[str, Any]]:
        r = s.runs
        newest = (select(r.c.book, func.max(r.c.started_at).label("m"))
                  .where(r.c.book.in_(names)).group_by(r.c.book).subquery())
        rows = conn.execute(select(r).join(
            newest, (r.c.book == newest.c.book) & (r.c.started_at == newest.c.m))).mappings()
        return {row["book"]: dict(row) for row in rows}

    @staticmethod
    def _latest_balances(conn: Any, names: Sequence[str]) -> dict[str, dict[str, Any]]:
        b = s.balance_snapshots
        newest = (select(func.max(b.c.id).label("id"))
                  .where(b.c.book.in_(names)).group_by(b.c.book).subquery())
        # Highest id per book = latest written. Snapshots are appended in time
        # order by one engine per book (the lease), so id order is time order.
        rows = conn.execute(select(b).where(b.c.id.in_(select(newest.c.id)))).mappings()
        return {row["book"]: dict(row) for row in rows}

    # ── consolidated totals ─────────────────────────────────

    def consolidated(self, books: Iterable[BookSummary] | None = None) -> list[dict[str, Any]]:
        """
        Totals per currency over books that have a balance:
        ``[{currency, equity, cash, unrealised_pnl, open_positions, books,
        stale_books, updated_at}]``. ``updated_at`` is the *oldest* book's
        snapshot time, so the phone never shows a total as fresher than its
        stalest part.
        """
        groups: dict[str, list[BookSummary]] = {}
        for bk in (self.books() if books is None else books):
            if bk.equity is not None:
                groups.setdefault(bk.currency, []).append(bk)
        out = []
        for cur in sorted(groups):
            g = groups[cur]
            stamps = [bk.updated_at for bk in g if bk.updated_at is not None]
            out.append({
                "currency": cur,
                "equity": _round(sum(bk.equity or 0.0 for bk in g)),
                "cash": _round(sum(bk.cash or 0.0 for bk in g)),
                "unrealised_pnl": _round(sum(bk.unrealised_pnl or 0.0 for bk in g)),
                "open_positions": sum(bk.open_positions for bk in g),
                "books": [bk.book for bk in g],
                "stale_books": [bk.book for bk in g if bk.stale],
                "updated_at": min(stamps) if stamps else None,
            })
        return out

    # ── consolidated history (same shape as HistorySource) ─

    def _members(self, books: Sequence[str] | None, currency: str | None) -> list[str]:
        names = list(books) if books is not None else self.book_names()
        if currency is None:
            # Default to the currency most books use; mixing would be meaningless.
            curs = {bk.book: bk.currency for bk in self.books() if bk.book in names}
            if not curs:
                return names
            counts: dict[str, int] = {}
            for c in curs.values():
                counts[c] = counts.get(c, 0) + 1
            currency = max(sorted(counts), key=lambda c: counts[c])
            return [b for b in names if curs.get(b, currency) == currency]
        curs = {bk.book: bk.currency for bk in self.books()}
        return [b for b in names if curs.get(b, "USD") == currency]

    def consolidated_balances(self, since: datetime | None = None, *,
                              books: Sequence[str] | None = None,
                              currency: str | None = None,
                              limit: int = 50_000) -> list[dict[str, Any]]:
        """
        One summed snapshot row per moment any member book snapshotted:
        ``{timestamp, equity, cash, books}``, oldest first. Each book
        contributes its latest value at or before that moment (forward fill);
        a book contributes nothing before its first snapshot. When ``since``
        is given, each book's last snapshot before it seeds the fill, so the
        first point already includes every book that existed then.
        """
        members = self._members(books, currency)
        if not members:
            return []
        t = s.balance_snapshots
        events: list[tuple[datetime, int, str, float, float]] = []
        with self.store.engine.connect() as conn:
            for b in members:
                if since is not None:
                    seed = conn.execute(
                        select(t.c.timestamp, t.c.id, t.c.equity, t.c.cash)
                        .where(t.c.book == b, t.c.timestamp < utc(since))
                        .order_by(desc(t.c.timestamp), desc(t.c.id)).limit(1)).first()
                    if seed is not None:
                        # Pin the seed to `since` so the curve starts at the range start.
                        events.append((_aware(since), seed.id, b, float(seed.equity),
                                       float(seed.cash)))
                stmt = (select(t.c.timestamp, t.c.id, t.c.equity, t.c.cash)
                        .where(t.c.book == b).order_by(t.c.timestamp, t.c.id).limit(limit))
                if since is not None:
                    stmt = stmt.where(t.c.timestamp >= utc(since))
                for row in conn.execute(stmt):
                    events.append((_aware(row.timestamp), row.id, b, float(row.equity),
                                   float(row.cash)))
        events.sort(key=lambda e: (e[0], e[1]))
        last: dict[str, tuple[float, float]] = {}
        out: list[dict[str, Any]] = []
        for ts, _id, b, eq, cash in events:
            last[b] = (eq, cash)
            point = {"timestamp": ts,
                     "equity": _round(sum(v[0] for v in last.values())),
                     "cash": _round(sum(v[1] for v in last.values())),
                     "books": len(last)}
            if out and out[-1]["timestamp"] == ts:
                out[-1] = point          # several books at one instant → one point
            else:
                out.append(point)
        return out[-limit:]

    def consolidated_trades(self, since: datetime | None = None, *,
                            books: Sequence[str] | None = None,
                            currency: str | None = None,
                            limit: int = 50_000) -> list[dict[str, Any]]:
        """Closed trades of every member book, newest first."""
        members = self._members(books, currency)
        if not members:
            return []
        t = s.trades
        stmt = (select(t).where(t.c.book.in_(members))
                .order_by(desc(t.c.exit_time)).limit(limit))
        if since is not None:
            stmt = stmt.where(t.c.exit_time >= utc(since))
        with self.store.engine.connect() as conn:
            return TradingStore._rows(conn.execute(stmt))

    def book_flows(self, book: str, since: datetime | None = None) -> list[Flow]:
        """
        Deposits and withdrawals of one book, same timing rules as
        ``FundingService.flows`` (deposits count when settled, withdrawals
        when submitted). Empty when funding isn't set up.
        """
        if self.funding_engine is None:
            return []
        from trading_ai.funding.models import Direction, TransferStatus
        from trading_ai.funding.store import FundingStore
        fs = FundingStore(self.funding_engine, book=book)
        out = []
        for tr in fs.list_transfers(limit=10_000,
                                    statuses=[TransferStatus.SETTLED, TransferStatus.SUBMITTED]):
            if tr.direction == Direction.DEPOSIT and tr.status != TransferStatus.SETTLED:
                continue
            at = tr.updated_at if tr.direction == Direction.DEPOSIT else tr.created_at
            if since is None or at >= since:
                out.append(Flow(at, tr.signed_cents / 100.0))
        return out

    def consolidated_flows(self, since: datetime | None = None, *,
                           books: Sequence[str] | None = None,
                           currency: str | None = None) -> list[Flow]:
        """
        Cash flows of the consolidated curve: each book's own funding flows,
        plus a synthetic inflow of a book's first equity at the moment it
        joins the curve, when that is after the curve started. Without it,
        adding a second account would show up as a day of huge profit.
        """
        members = self._members(books, currency)
        if not members:
            return []
        t = s.balance_snapshots
        firsts: list[tuple[datetime, float]] = []
        with self.store.engine.connect() as conn:
            for b in members:
                row = conn.execute(select(t.c.timestamp, t.c.equity).where(t.c.book == b)
                                   .order_by(t.c.timestamp, t.c.id).limit(1)).first()
                if row is not None:
                    firsts.append((_aware(row.timestamp), float(row.equity)))
        out: list[Flow] = []
        if firsts:
            start = min(ts for ts, _ in firsts)
            for ts, eq in firsts:
                if ts > start and (since is None or ts >= _aware(since)):
                    out.append(Flow(ts, eq))
        for b in members:
            out.extend(self.book_flows(b, since))
        out.sort(key=lambda f: f.timestamp)
        return out


def _aware(ts: datetime) -> datetime:
    out = utc(ts)
    assert out is not None
    return out


def _f(row: dict[str, Any] | None, key: str) -> float | None:
    if not row or row.get(key) is None:
        return None
    return float(row[key])


def _round(x: float) -> float:
    return round(x, 8)


def now_utc() -> datetime:
    return datetime.now(UTC)
