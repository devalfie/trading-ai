"""
Schema v6: funding transfers and ledger postings belong to a book.

Before v6 the funding tables had no book, so two books sharing one database
(for example an Alpaca paper account and the live one) saw each other's
deposits and withdrawals, and cash conservation broke. v6 adds a ``book``
column to ``funding_transfers`` and ``funding_ledger`` and assigns existing
rows to the one book they can belong to.

Which book? Funding only ever runs for a real broker account or a *named*
paper book (``main.run``), never for throwaway ``run:<id>`` paper runs. So the
candidates are the books in ``runs`` that don't start with ``run:``:

* exactly one candidate: existing rows go to it;
* none yet (funding used from the CLI before any run): rows stay unassigned
  and the first ``FundingStore`` opened with a book adopts them;
* several: the upgrade stops and says which ones, because guessing would put
  money in the wrong account. Set ``TRADING_FUNDING_BACKFILL_BOOK=<book>``
  and start again.
"""

from __future__ import annotations

import os

from loguru import logger
from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection, Engine

BACKFILL_ENV = "TRADING_FUNDING_BACKFILL_BOOK"
_TABLES = ("funding_transfers", "funding_ledger")


class FundingBookError(RuntimeError):
    """Existing funding rows can't be assigned to a book without the owner's choice."""


def _has(conn: Connection, table: str) -> bool:
    return inspect(conn).has_table(table)


def _add_book_column(conn: Connection, table: str) -> None:
    if not _has(conn, table):
        return  # funding tables are created lazily; create_all adds the column
    cols = {c["name"] for c in inspect(conn).get_columns(table)}
    if "book" not in cols:
        conn.execute(text(f"ALTER TABLE {table} ADD COLUMN book VARCHAR(128)"))
    conn.execute(text(f"CREATE INDEX IF NOT EXISTS ix_{table}_book ON {table} (book)"))


def _unassigned(conn: Connection) -> int:
    n = 0
    for table in _TABLES:
        if _has(conn, table):
            n += int(conn.execute(text(f"SELECT COUNT(*) FROM {table} WHERE book IS NULL"))
                     .scalar_one())
    return n


def funding_books(conn: Connection) -> set[str]:
    """Books that already own funding rows."""
    out: set[str] = set()
    for table in _TABLES:
        if _has(conn, table):
            out |= {r[0] for r in conn.execute(
                text(f"SELECT DISTINCT book FROM {table} WHERE book IS NOT NULL"))}
    return out


def fundable_books(conn: Connection) -> set[str]:
    """Books in the trading history that funding could have run for."""
    if not _has(conn, "runs"):
        return set()
    return {r[0] for r in conn.execute(
        text("SELECT DISTINCT book FROM runs WHERE book NOT LIKE 'run:%'"))}


def assign_unassigned(conn: Connection, book: str) -> int:
    """Give every funding row without a book to ``book``. Returns rows changed."""
    n = 0
    for table in _TABLES:
        if _has(conn, table):
            res = conn.execute(text(f"UPDATE {table} SET book = :b WHERE book IS NULL"),
                               {"b": book})
            n += int(res.rowcount or 0)
    return n


def _v6_funding_book(conn: Connection) -> None:
    """Migration step: add the columns, then backfill (see module docstring)."""
    for table in _TABLES:
        _add_book_column(conn, table)
    if _unassigned(conn) == 0:
        return
    chosen = os.environ.get(BACKFILL_ENV, "").strip()
    if not chosen:
        candidates = fundable_books(conn) | funding_books(conn)
        if len(candidates) > 1:
            raise FundingBookError(
                "Existing deposits/withdrawals can't be assigned to an account "
                f"automatically: this database has several books ({', '.join(sorted(candidates))}). "
                f"Set {BACKFILL_ENV}=<book> to the one they belong to and start again.")
        if not candidates:
            logger.warning("Funding rows have no book yet; the first account to open "
                           "funding will adopt them.")
            return
        chosen = next(iter(candidates))
    n = assign_unassigned(conn, chosen)
    logger.warning(f"Schema v6: assigned {n} existing funding rows to book {chosen!r}")


def ensure_book_columns(engine: Engine) -> None:
    """Idempotent column part of v6, for FundingStore's own start-up (tables
    created by older code on a database already at v6)."""
    with engine.begin() as conn:
        for table in _TABLES:
            _add_book_column(conn, table)


def adopt_unassigned(engine: Engine, book: str) -> int:
    """
    Called when a FundingStore opens for ``book``. Rows left without a book
    (written before v6, or by the unscoped CLI) are adopted only when this is
    the only book they could belong to; otherwise they are left alone and an
    error is logged. Returns rows adopted.
    """
    with engine.begin() as conn:
        if _unassigned(conn) == 0:
            return 0
        others = (fundable_books(conn) | funding_books(conn)) - {book}
        if others and os.environ.get(BACKFILL_ENV, "").strip() != book:
            logger.error(
                f"Funding: rows without a book can't be adopted by {book!r} because other "
                f"books exist ({', '.join(sorted(others))}). They stay hidden; assign them "
                f"with {BACKFILL_ENV} and a restart, or from the database.")
            return 0
        n = assign_unassigned(conn, book)
    logger.warning(f"Funding: adopted {n} rows without a book into {book!r}")
    return n
