"""
Database access for funding. Shares the trading database engine.

A store opened with ``book=`` (the normal case, see ``main.run``) reads and
writes only that book's transfers and ledger postings (schema v6,
funding/books.py). ``book=None`` is the unscoped admin view used by the
funding CLI: it sees every book, and postings it writes inherit the book of
their transfer.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import desc, func, insert, select, update
from sqlalchemy.engine import Connection, Engine

from trading_ai.funding import books
from trading_ai.funding import schema as s
from trading_ai.funding.models import BankAccount, Direction, Transfer, TransferStatus
from trading_ai.storage import chain


def _utc(ts: datetime | None) -> datetime | None:
    if ts is None:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def _now() -> datetime:
    return datetime.now(UTC)


class FundingStore:
    def __init__(self, engine: Engine, book: str | None = None) -> None:
        self.engine = engine
        self.book = book
        s.metadata.create_all(engine)
        chain.ensure_audit_chain_columns(engine)   # v4 on databases made before the chain
        from trading_ai.funding.matcher import ensure_match_columns  # lazy: import cycle
        ensure_match_columns(engine)               # v5 on databases made before the matcher
        books.ensure_book_columns(engine)          # v6 on tables made before books
        if book is not None:
            books.adopt_unassigned(engine, book)

    def _scoped(self, stmt: Any, table: Any) -> Any:
        """Limit ``stmt`` to this store's book (no-op for the unscoped admin view)."""
        return stmt if self.book is None else stmt.where(table.c.book == self.book)

    # ── bank accounts ───────────────────────────────────────

    def insert_bank_account(self, acct: BankAccount) -> None:
        with self.engine.begin() as conn:
            conn.execute(insert(s.bank_accounts).values(
                account_id=acct.account_id, label=acct.label, last4=acct.last4,
                provider_ref=acct.provider_ref, created_at=acct.created_at,
                withdrawals_allowed_from=acct.withdrawals_allowed_from, active=acct.active))

    def set_bank_account_active(self, account_id: str, active: bool) -> bool:
        with self.engine.begin() as conn:
            res = conn.execute(update(s.bank_accounts)
                               .where(s.bank_accounts.c.account_id == account_id)
                               .values(active=active))
            return bool(res.rowcount)

    def get_bank_account(self, account_id: str) -> BankAccount | None:
        with self.engine.connect() as conn:
            row = conn.execute(select(s.bank_accounts).where(
                s.bank_accounts.c.account_id == account_id)).mappings().first()
        return self._acct(row) if row else None

    def list_bank_accounts(self, include_inactive: bool = False) -> list[BankAccount]:
        stmt = select(s.bank_accounts).order_by(s.bank_accounts.c.created_at)
        if not include_inactive:
            stmt = stmt.where(s.bank_accounts.c.active.is_(True))
        with self.engine.connect() as conn:
            return [self._acct(r) for r in conn.execute(stmt).mappings()]

    @staticmethod
    def _acct(r: Any) -> BankAccount:
        return BankAccount(
            account_id=r["account_id"], label=r["label"], last4=r["last4"],
            provider_ref=r["provider_ref"], created_at=_utc(r["created_at"]),  # type: ignore[arg-type]
            withdrawals_allowed_from=_utc(r["withdrawals_allowed_from"]),  # type: ignore[arg-type]
            active=bool(r["active"]))

    # ── transfers ───────────────────────────────────────────

    def insert_transfer(self, conn: Connection, values: dict[str, Any]) -> None:
        conn.execute(insert(s.transfers).values(**{"book": self.book, **values}))

    def transfer_row(self, transfer_id: str, conn: Connection | None = None) -> dict[str, Any] | None:
        stmt = self._scoped(select(s.transfers).where(s.transfers.c.transfer_id == transfer_id),
                            s.transfers)
        if conn is not None:
            row = conn.execute(stmt).mappings().first()
        else:
            with self.engine.connect() as c:
                row = c.execute(stmt).mappings().first()
        return dict(row) if row else None

    def transfer_by_key(self, key: str, conn: Connection) -> dict[str, Any] | None:
        """Not scoped: keys are unique across books, so the caller must see a clash."""
        row = conn.execute(select(s.transfers).where(
            s.transfers.c.idempotency_key == key)).mappings().first()
        return dict(row) if row else None

    def get_transfer(self, transfer_id: str) -> Transfer | None:
        row = self.transfer_row(transfer_id)
        return self.to_transfer(row) if row else None

    def update_transfer(self, conn: Connection, transfer_id: str, expect: TransferStatus,
                        **values: Any) -> bool:
        """Compare-and-set on status, so two racing confirms can't both submit."""
        values["updated_at"] = _now()
        res = conn.execute(self._scoped(update(s.transfers), s.transfers)
                           .where(s.transfers.c.transfer_id == transfer_id)
                           .where(s.transfers.c.status == expect.value)
                           .values(**values))
        return bool(res.rowcount)

    def list_transfers(self, limit: int = 50,
                       statuses: Iterable[TransferStatus] | None = None,
                       conn: Connection | None = None) -> list[Transfer]:
        stmt = self._scoped(select(s.transfers), s.transfers).order_by(
            desc(s.transfers.c.created_at)).limit(limit)
        if statuses is not None:
            stmt = stmt.where(s.transfers.c.status.in_([x.value for x in statuses]))
        if conn is not None:
            return [self.to_transfer(dict(r)) for r in conn.execute(stmt).mappings()]
        with self.engine.connect() as c:
            return [self.to_transfer(dict(r)) for r in c.execute(stmt).mappings()]

    def withdrawn_since(self, conn: Connection, since: datetime) -> int:
        """Cents withdrawn (in flight or settled) since ``since``."""
        t = s.transfers
        stmt = select(func.coalesce(func.sum(t.c.amount_cents), 0)).where(
            t.c.direction == Direction.WITHDRAWAL.value,
            t.c.status.in_([TransferStatus.SUBMITTED.value, TransferStatus.SETTLED.value,
                            TransferStatus.AWAITING_CONFIRMATION.value]),
            t.c.created_at >= since)
        return int(conn.execute(self._scoped(stmt, t)).scalar_one())

    @staticmethod
    def to_transfer(r: dict[str, Any]) -> Transfer:
        return Transfer(
            transfer_id=r["transfer_id"], direction=Direction(r["direction"]),
            amount_cents=int(r["amount_cents"]), currency=r["currency"],
            bank_account_id=r["bank_account_id"], status=TransferStatus(r["status"]),
            idempotency_key=r["idempotency_key"], created_at=_utc(r["created_at"]),  # type: ignore[arg-type]
            updated_at=_utc(r["updated_at"]),  # type: ignore[arg-type]
            challenge_expires_at=_utc(r["challenge_expires_at"]),
            provider=r["provider"], provider_ref=r["provider_ref"],
            failure_reason=r["failure_reason"], requested_via=r["requested_via"],
            settled_by=r.get("settled_by"), matched_activity_id=r.get("matched_activity_id"),
            book=r.get("book"))

    # ── ledger ──────────────────────────────────────────────

    def post(self, conn: Connection, txn_id: str, entries: list[tuple[str, int]],
             transfer_id: str | None = None, memo: str = "") -> None:
        """Write one balanced transaction. Refuses anything that doesn't sum to zero."""
        if sum(a for _, a in entries) != 0:
            raise ValueError(f"unbalanced ledger transaction {txn_id}: {entries}")
        book = self.book
        if book is None and transfer_id is not None:   # unscoped CLI: follow the transfer
            book = conn.execute(select(s.transfers.c.book).where(
                s.transfers.c.transfer_id == transfer_id)).scalar()
        now = _now()
        conn.execute(insert(s.ledger), [
            {"txn_id": txn_id, "account": acc, "amount_cents": amt,
             "transfer_id": transfer_id, "memo": memo, "book": book, "created_at": now}
            for acc, amt in entries])

    def balances(self) -> dict[str, int]:
        l_ = s.ledger
        with self.engine.connect() as conn:
            stmt = self._scoped(select(l_.c.account, func.sum(l_.c.amount_cents)), l_)
            rows = conn.execute(stmt.group_by(l_.c.account)).all()
        return {acc: int(total) for acc, total in rows}

    def ledger_entries(self, transfer_id: str) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            return [dict(r) for r in conn.execute(
                self._scoped(select(s.ledger), s.ledger)
                .where(s.ledger.c.transfer_id == transfer_id)
                .order_by(s.ledger.c.entry_id)).mappings()]

    # ── audit ───────────────────────────────────────────────

    def audit(self, actor: str, action: str, result: str, target: str | None = None,
              conn: Connection | None = None, **detail: Any) -> None:
        if self.book is not None:
            detail.setdefault("book", self.book)
        values = {"at": _now(), "actor": actor, "action": action, "target": target,
                  "result": result, "detail": json.dumps(detail, default=str, sort_keys=True)}
        if conn is not None:
            self._append_audit(conn, values)
        else:
            with self.engine.begin() as c:
                self._append_audit(c, values)

    @staticmethod
    def _append_audit(conn: Connection, values: dict[str, Any]) -> None:
        """Insert one hash-chained audit row (see storage/chain.py)."""
        with chain.write_lock():
            chain.pg_xact_lock(conn, "audit_log")
            last = conn.execute(select(s.audit_log.c.id, s.audit_log.c.hash)
                                .order_by(desc(s.audit_log.c.id)).limit(1)).first()
            row_id = (last.id if last else 0) + 1
            prev = (last.hash if last and last.hash else chain.GENESIS)
            fields = {"id": row_id, **values}
            conn.execute(insert(s.audit_log).values(
                **fields, prev_hash=prev, hash=chain.link_hash(prev, fields)))

    def audit_entries(self, limit: int = 100, action_prefix: str | None = None) -> list[dict[str, Any]]:
        stmt = select(s.audit_log).order_by(desc(s.audit_log.c.id)).limit(limit)
        if action_prefix:
            stmt = stmt.where(s.audit_log.c.action.startswith(action_prefix))
        with self.engine.connect() as conn:
            out = []
            for r in conn.execute(stmt).mappings():
                d = dict(r)
                d["at"] = _utc(d["at"])
                d["detail"] = json.loads(d["detail"] or "{}")
                out.append(d)
            return out
