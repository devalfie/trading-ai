"""
trading_ai.api.accounts
=======================
Multi-account view for the phone (API contract v1.4, additive).

``GET /api/v1/accounts`` lists every account (book) in the database with its
latest balance, plus consolidated totals per currency. The phone uses it for
an account switcher; each book's ``book`` value can then be passed as
``?book=`` to the read endpoints (``all`` = consolidated).

:class:`AccountsApi` is what ``create_app`` uses to serve ``?book=``:
``history(book)`` returns an object with the same ``balances / trades /
flows`` interface as :class:`~trading_ai.api.history.HistorySource`, so the
existing equity, daily P&L and performance code works unchanged for another
book or for the consolidated set.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, field_serializer

from trading_ai.analytics.performance import Flow
from trading_ai.api.history import HistorySource
from trading_ai.storage.accounts import CONSOLIDATED, AccountsReader, UnknownBookError


def _iso(v: datetime | None) -> str | None:
    if v is None:
        return None
    return (v if v.tzinfo else v.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


class BookOut(BaseModel):
    book: str
    label: str
    broker: str
    mode: str
    currency: str
    equity: float | None
    cash: float | None
    buying_power: float | None
    unrealised_pnl: float | None
    open_positions: int
    updated_at: datetime | None
    running: bool
    stale: bool
    is_default: bool

    @field_serializer("updated_at")
    def _ts(self, v: datetime | None) -> str | None:
        return _iso(v)


class ConsolidatedOut(BaseModel):
    currency: str
    equity: float
    cash: float
    unrealised_pnl: float
    open_positions: int
    books: list[str]
    stale_books: list[str]
    updated_at: datetime | None

    @field_serializer("updated_at")
    def _ts(self, v: datetime | None) -> str | None:
        return _iso(v)


class AccountsOut(BaseModel):
    default_book: str | None
    books: list[BookOut]
    consolidated: list[ConsolidatedOut]
    as_of: datetime

    @field_serializer("as_of")
    def _ts(self, v: datetime) -> str | None:
        return _iso(v)


class ConsolidatedHistory:
    """``HistorySource``-shaped view over every book (one currency)."""

    def __init__(self, reader: AccountsReader, max_rows: int = 50_000) -> None:
        self.reader = reader
        self.book = CONSOLIDATED
        self.max_rows = max_rows

    def balances(self, since: datetime | None = None) -> list[dict[str, Any]]:
        return self.reader.consolidated_balances(since, limit=self.max_rows)

    def sleeve_symbols(self) -> set[str]:
        return {sym for b in self.reader.book_names()
                for sym in self.reader.store.sleeve_symbols(b)}

    def trades(self, since: datetime | None = None) -> list[dict[str, Any]]:
        return self.reader.consolidated_trades(since, limit=self.max_rows)

    def flows(self, since: datetime | None = None) -> list[Flow]:
        return self.reader.consolidated_flows(since)

    def interest(self, since: datetime | None = None) -> list[Flow]:
        return [f for b in self.reader.book_names()
                for f in HistorySource(self.reader.store, book=b).interest(since)]


class AccountsApi:
    """
    Resolve ``?book=`` for the read endpoints.

    ``default`` is the HistorySource of the engine's own book; it is returned
    for no ``?book=`` (so old phone builds see exactly what they saw before)
    and for ``?book=<own book>``.
    """

    def __init__(self, reader: AccountsReader, default: HistorySource | None) -> None:
        self.reader = reader
        self.default = default

    @property
    def default_book(self) -> str | None:
        return self.default.book if self.default is not None else None

    def resolve(self, book: str | None) -> str | None:
        try:
            return self.reader.resolve(book, self.default_book)
        except UnknownBookError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc

    def is_own(self, book: str | None) -> bool:
        """True when ``?book=`` means the engine's own book (live broker data applies)."""
        return self.resolve(book) == self.default_book

    def history(self, book: str | None) -> Any:
        b = self.resolve(book)
        if b == self.default_book and self.default is not None:
            return self.default
        if b == CONSOLIDATED:
            return ConsolidatedHistory(self.reader)
        if b is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no book to report on")

        def flows(since: datetime | None, _b: str = b) -> list[Flow]:
            return self.reader.book_flows(_b, since)

        return HistorySource(self.reader.store, book=b, flows=flows)

    def positions(self, book: str | None) -> list[dict[str, Any]]:
        """Stored positions (last engine sync) for another book or all of them."""
        b = self.resolve(book)
        if b == CONSOLIDATED:
            visible = set(self.reader.book_names())
            return [p for p in self.reader.store.current_positions() if p["book"] in visible]
        rows: list[dict[str, Any]] = self.reader.store.current_positions(b)
        return rows

    def trade_source(self, book: str | None) -> Any:
        """A ``TradeSource`` over stored trades for another book or all of them."""
        from trading_ai.storage.store import StoredTradeSource
        b = self.resolve(book)
        if b == CONSOLIDATED:
            return _ConsolidatedTradeSource(self.reader)
        return StoredTradeSource(self.reader.store, book=b, limit=5_000)

    def summary(self) -> AccountsOut:
        default = self.default_book
        books = self.reader.books(also=[default] if default else [])
        return AccountsOut(
            default_book=default,
            books=[BookOut(**b.as_dict(), is_default=b.book == default) for b in books],
            # Totals cover the visible books only (never a throwaway run: book),
            # matching what ?book=all charts.
            consolidated=[ConsolidatedOut(**c) for c in self.reader.consolidated(
                [b for b in books if self.reader.visible(b.book)])],
            as_of=datetime.now(UTC),
        )


class _ConsolidatedTradeSource:
    def __init__(self, reader: AccountsReader) -> None:
        self.reader = reader

    def list_trades(self) -> list[Any]:
        from trading_ai.storage.store import StoredTradeSource
        out: list[Any] = []
        for b in self.reader.book_names():
            out.extend(StoredTradeSource(self.reader.store, book=b, limit=5_000).list_trades())
        return out


def accounts_router(api: AccountsApi, dependencies: list[Any] | None = None) -> APIRouter:
    router = APIRouter(prefix="/api/v1", dependencies=dependencies or [])

    @router.get("/accounts", response_model=AccountsOut)
    def accounts() -> AccountsOut:
        try:
            return api.summary()
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                                "database unavailable (accounts)") from exc

    return router
