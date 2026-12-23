"""
trading_ai.api.history
======================
What the analytics endpoints read: the database store plus the book (the
account) to report on. Cash flows default to none until the funding
ledger supplies them.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from trading_ai.analytics.performance import Flow


@dataclass
class HistorySource:
    store: Any                      # trading_ai.storage.TradingStore
    book: str | None
    flows: Callable[[datetime | None], list[Flow]] = field(default=lambda since: [])
    max_rows: int = 50_000

    def balances(self, since: datetime | None = None) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = self.store.balance_history(
            book=self.book, since=since, limit=self.max_rows)
        return rows

    def interest(self, since: datetime | None = None) -> list[Flow]:
        """Interest on idle cash: in the equity, but not made by trading."""
        return [Flow(r["timestamp"], float(r["amount"]))
                for r in self.store.income_rows(self.book, since, source="interest")]

    def sleeve_symbols(self) -> set[str]:
        return self.store.sleeve_symbols(self.book)

    def trades(self, since: datetime | None = None) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = self.store.recent_trades(limit=self.max_rows, book=self.book)
        if since is not None:
            rows = [r for r in rows if r["exit_time"] >= since]
        return rows
