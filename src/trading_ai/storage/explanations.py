"""
Saved plain-words explanations, one per order the engine sends.

Keyed by the order's ``client_id`` (the idempotency key the engine sets just
before submitting), which is also the public ``explanation_id``. Own MetaData
(like the funding and device tables), so the table needs no schema version:
it is created on first use.

How a closed trade finds its explanation: ``trades.signal_id`` is the entry
order's signal id, saved here too. The exit reason is read live from the notes
on ``trades.exit_order_id`` (``stop-loss ... hit``, ``reversal signal``,
``close_all`` for the kill switch, ...), see
:func:`trading_ai.explainability.plain.describe_exit`.

Saving never raises: an explanation must never stop an order going out.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from loguru import logger
from sqlalchemy import Column, DateTime, MetaData, String, Table, Text, desc, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from trading_ai.core.models import Order, Signal
from trading_ai.explainability.plain import describe_exit, explain_entry
from trading_ai.risk.risk_manager import RiskCheckResult

metadata = MetaData()

explanations = Table(
    "explanations", metadata,
    Column("explanation_id", String(128), primary_key=True),   # = orders.client_id
    Column("book", String(128), index=True),
    Column("symbol", String(32), nullable=False),
    Column("order_id", String(64)),
    Column("signal_id", String(64), index=True),
    Column("strategy_id", String(64)),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("payload", Text, nullable=False),                   # JSON from explain_entry
)


class ExplanationStore:
    """Save and read explanations. ``book`` labels rows written by this engine."""

    def __init__(self, engine: Engine, book: str | None = None) -> None:
        self.engine = engine
        self.book = book
        metadata.create_all(engine)

    # ── write ────────────────────────────────────────────────

    def save(
        self,
        signal: Signal,
        order: Order,
        risk_result: RiskCheckResult | None = None,
    ) -> str | None:
        """
        Save why ``order`` was placed. Call after ``order.client_id`` is set.
        Returns the explanation id, or None if nothing was saved (no client id,
        or an error, which is logged). Saving the same client id twice keeps
        the first row (a retried submit explains the same decision).
        """
        cid = order.client_id
        if not cid:
            logger.warning(f"Explanation skipped for {order.symbol}: order has no client_id")
            return None
        try:
            payload = explain_entry(signal, order, risk_result)
            row = {
                "explanation_id": cid,
                "book": self.book,
                "symbol": order.symbol,
                "order_id": order.order_id,
                "signal_id": order.signal_id or signal.signal_id,
                "strategy_id": order.strategy_id,
                "created_at": datetime.now(UTC),
                "payload": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            }
            with self.engine.begin() as conn:
                conn.execute(explanations.insert().values(**row))
            return cid
        except IntegrityError:
            return cid
        except Exception as exc:  # noqa: BLE001 - never block trading
            logger.error(f"Could not save explanation for {order.symbol} ({cid}): {exc}")
            return None

    # ── read ─────────────────────────────────────────────────

    def get(self, explanation_id: str) -> dict[str, Any] | None:
        """The explanation for one order client id, or None."""
        with self.engine.connect() as conn:
            row = conn.execute(select(explanations).where(
                explanations.c.explanation_id == explanation_id)).mappings().first()
        return self._out(dict(row)) if row else None

    def for_trade(self, trade_id: str) -> dict[str, Any] | None:
        """
        The explanation for a closed trade (entry reasons plus how it ended),
        or None if the trade is unknown or its entry was never explained.
        """
        from trading_ai.storage import schema as s

        with self.engine.connect() as conn:
            trade = conn.execute(select(s.trades).where(
                s.trades.c.trade_id == trade_id)).mappings().first()
            if trade is None or not trade["signal_id"]:
                return None
            row = conn.execute(
                select(explanations)
                .where(explanations.c.signal_id == trade["signal_id"])
                .order_by(desc(explanations.c.created_at))
                .limit(1)
            ).mappings().first()
            if row is None:
                return None
            notes = None
            if trade["exit_order_id"]:
                notes = conn.execute(select(s.orders.c.notes).where(
                    s.orders.c.order_id == trade["exit_order_id"])).scalar()
        out = self._out(dict(row))
        exit_info = describe_exit(notes)
        out["trade_id"] = trade_id
        out["exit"] = {
            **exit_info,
            "price": trade["exit_price"],
            "at": _iso(trade["exit_time"]),
            "net_pnl": trade["net_pnl"],
        }
        return out

    def ids_for_signals(self, signal_ids: Iterable[str | None]) -> dict[str, str]:
        """``{signal_id: explanation_id}`` for the given signals (for list endpoints)."""
        wanted = sorted({sid for sid in signal_ids if sid})
        if not wanted:
            return {}
        out: dict[str, str] = {}
        with self.engine.connect() as conn:
            for i in range(0, len(wanted), 500):
                rows = conn.execute(
                    select(explanations.c.signal_id, explanations.c.explanation_id,
                           explanations.c.created_at)
                    .where(explanations.c.signal_id.in_(wanted[i:i + 500]))
                    .order_by(explanations.c.created_at)
                )
                for sid, eid, _ in rows:
                    out[sid] = eid  # latest wins
        return out

    @staticmethod
    def _out(row: dict[str, Any]) -> dict[str, Any]:
        payload = json.loads(row["payload"])
        return {
            "explanation_id": row["explanation_id"],
            "order_id": row["order_id"],
            "created_at": _iso(row["created_at"]),
            **payload,
            "exit": None,
        }


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:  # SQLite drops the zone; everything is stored in UTC
        value = value.replace(tzinfo=UTC)
    return value.isoformat()
