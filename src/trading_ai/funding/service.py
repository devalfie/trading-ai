"""
trading_ai.funding.service
==========================
The only place that moves money. See the package docstring for the rules.

Transfer lifecycle::

    request ──► awaiting_confirmation ──confirm──► submitted ──► settled
                    │        │                         └───────► failed
                 cancel    expires (challenge TTL)
                    ▼        ▼
               cancelled   expired

Ledger accounts (integer cents, every transaction sums to zero)::

    cash                  money in the trading account
    bank:<account_id>     the outside bank account (negative = money came from it)
    transit:deposit       deposits submitted but not yet arrived
    transit:withdrawal    withdrawals submitted but not yet arrived
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from loguru import logger

from trading_ai.analytics.performance import Flow
from trading_ai.funding.models import (
    BankAccount,
    Direction,
    FundingError,
    FundingLimits,
    Transfer,
    TransferStatus,
    format_cents,
    parse_amount,
)
from trading_ai.funding.providers import FundingProvider, ProviderResult, ProviderState
from trading_ai.funding.store import FundingStore

MAX_CONFIRM_ATTEMPTS = 5
_KEY_RE = re.compile(r"^[A-Za-z0-9_\-]{8,128}$")


def _hash(challenge: str) -> str:
    return hashlib.sha256(challenge.encode()).hexdigest()


class FundingService:
    """
    Parameters
    ----------
    store           : FundingStore
    provider        : SimulatedProvider / ManualProvider / ...
    available_cash  : returns cash (in currency units) the broker reports now
    limits          : caps and timings
    on_flow         : called with (amount, transfer) whenever money is taken
                      to have left or entered the trading account, so the
                      engine can shift its P&L baselines (a deposit isn't
                      profit, a withdrawal isn't a loss). Withdrawals count
                      from confirmation (the money may leave at any moment),
                      deposits from settlement; a failed withdrawal reverses.
    clock           : injectable for tests
    """

    def __init__(self, store: FundingStore, provider: FundingProvider,
                 available_cash: Callable[[], float],
                 limits: FundingLimits | None = None,
                 on_flow: Callable[[float, Transfer], None] | None = None,
                 currency: str = "USD",
                 clock: Callable[[], datetime] | None = None) -> None:
        self.store = store
        self.provider = provider
        self.limits = limits or FundingLimits()
        self._cash = available_cash
        self._on_flow = on_flow
        self.currency = currency
        self._now = clock or (lambda: datetime.now(UTC))
        # What the engine has already been told, so restarts and transfers
        # settled from the CLI (another process) are applied exactly once.
        self._applied: dict[str, int] = self._desired_flows()

    # ── bank accounts (server CLI only) ─────────────────────

    def add_bank_account(self, label: str, last4: str, provider_ref: str | None = None,
                         actor: str = "cli") -> BankAccount:
        label = label.strip()
        if not label or len(label) > 64:
            raise FundingError("invalid_label", "label must be 1-64 characters")
        if not re.fullmatch(r"\d{4}", last4 or ""):
            raise FundingError("invalid_last4", "last4 must be exactly 4 digits")
        now = self._now()
        acct = BankAccount(
            account_id=f"ba_{uuid.uuid4().hex[:16]}", label=label, last4=last4,
            provider_ref=provider_ref, created_at=now,
            withdrawals_allowed_from=now + timedelta(hours=self.limits.cooling_off_hours),
            active=True)
        self.store.insert_bank_account(acct)
        self.store.audit(actor, "funding.bank_account.add", "ok", acct.account_id,
                         label=label, last4=last4)
        logger.warning(f"Funding: bank account added: {label} ••{last4} "
                       f"(withdrawals from {acct.withdrawals_allowed_from:%Y-%m-%d %H:%M} UTC)")
        return acct

    def disable_bank_account(self, account_id: str, actor: str = "cli") -> None:
        if not self.store.set_bank_account_active(account_id, False):
            raise FundingError("unknown_account", "no such bank account", 404)
        self.store.audit(actor, "funding.bank_account.disable", "ok", account_id)

    # ── request ─────────────────────────────────────────────

    def request(self, direction: str, amount: Any, bank_account_id: str,
                idempotency_key: str, actor: str) -> tuple[Transfer, str]:
        """
        Create a transfer awaiting confirmation. Returns (transfer, challenge).
        The challenge is shown once; send it back to ``confirm`` together with
        the amount typed again. Repeating a request with the same key and the
        same details returns the same transfer with a fresh challenge.
        """
        try:
            d = Direction(direction)
            cents = parse_amount(amount)
            if not _KEY_RE.match(idempotency_key or ""):
                raise FundingError("invalid_idempotency_key",
                                   "idempotency_key must be 8-128 letters, digits, - or _")
            bank = self._usable_bank(bank_account_id, d)
            self._check_amount(d, cents)
            self.expire_stale()
        except FundingError as exc:
            self.store.audit(actor, f"funding.{direction}.request", "refused",
                             bank_account_id, code=exc.code, amount=str(amount))
            raise

        challenge = secrets.token_urlsafe(16)
        now = self._now()
        expires = now + timedelta(seconds=self.limits.challenge_ttl_seconds)
        with self.store.engine.begin() as conn:
            existing = self.store.transfer_by_key(idempotency_key, conn)
            if existing is not None:
                same = (existing["direction"] == d.value and existing["amount_cents"] == cents
                        and existing["bank_account_id"] == bank.account_id
                        and (self.store.book is None or existing.get("book") == self.store.book))
                if not same:
                    raise FundingError("idempotency_conflict",
                                       "this idempotency_key was used for a different transfer", 409)
                if existing["status"] != TransferStatus.AWAITING_CONFIRMATION.value:
                    return self.store.to_transfer(existing), ""
                self.store.update_transfer(conn, existing["transfer_id"],
                                           TransferStatus.AWAITING_CONFIRMATION,
                                           challenge_hash=_hash(challenge),
                                           challenge_expires_at=expires)
                row = self.store.transfer_row(existing["transfer_id"], conn)
                assert row is not None
                return self.store.to_transfer(row), challenge

            pending = self.store.list_transfers(
                limit=self.limits.max_pending + 1, conn=conn,
                statuses=[TransferStatus.AWAITING_CONFIRMATION, TransferStatus.SUBMITTED])
            if len(pending) >= self.limits.max_pending:
                self.store.audit(actor, f"funding.{d.value}.request", "refused",
                                 bank.account_id, conn=conn, code="too_many_pending")
                raise FundingError("too_many_pending",
                                   f"already {len(pending)} transfers pending; confirm, cancel "
                                   "or wait for them first", 409)
            if d == Direction.WITHDRAWAL:
                self._check_daily(conn, cents)

            tid = f"tr_{uuid.uuid4().hex[:20]}"
            self.store.insert_transfer(conn, {
                "transfer_id": tid, "direction": d.value, "amount_cents": cents,
                "currency": self.currency, "bank_account_id": bank.account_id,
                "status": TransferStatus.AWAITING_CONFIRMATION.value,
                "idempotency_key": idempotency_key, "challenge_hash": _hash(challenge),
                "challenge_expires_at": expires, "confirm_attempts": 0,
                "provider": self.provider.name, "requested_via": actor,
                "created_at": now, "updated_at": now,
            })
            self.store.audit(actor, f"funding.{d.value}.request", "ok", tid, conn=conn,
                             amount=format_cents(cents), bank=bank.account_id)
            row = self.store.transfer_row(tid, conn)
        assert row is not None
        logger.warning(f"Funding: {d.value} of {format_cents(cents)} requested ({tid}), "
                       "awaiting confirmation")
        return self.store.to_transfer(row), challenge

    # ── confirm ─────────────────────────────────────────────

    def confirm(self, transfer_id: str, challenge: str, amount: Any, actor: str) -> Transfer:
        self.expire_stale()
        with self.store.engine.begin() as conn:
            row = self.store.transfer_row(transfer_id, conn)
            if row is None:
                raise FundingError("unknown_transfer", "no such transfer", 404)
            status = TransferStatus(row["status"])
            if status != TransferStatus.AWAITING_CONFIRMATION:
                raise FundingError("not_awaiting_confirmation",
                                   f"transfer is {status.value}", 409)
            try:
                typed = parse_amount(amount)
            except FundingError:
                typed = -1
            ok = (hmac.compare_digest(_hash(challenge or ""), row["challenge_hash"] or "")
                  and typed == row["amount_cents"])
            if not ok:
                attempts = int(row["confirm_attempts"]) + 1
                values: dict[str, Any] = {"confirm_attempts": attempts}
                if attempts >= MAX_CONFIRM_ATTEMPTS:
                    values["status"] = TransferStatus.CANCELLED.value
                    values["failure_reason"] = "too many wrong confirmations"
                self.store.update_transfer(conn, transfer_id,
                                           TransferStatus.AWAITING_CONFIRMATION, **values)
                self.store.audit(actor, "funding.confirm", "refused", transfer_id, conn=conn,
                                 attempts=attempts)
                # commit the attempt counter even though we refuse
        if not ok:
            raise FundingError("confirmation_mismatch",
                               "challenge or amount doesn't match", 403)

        transfer = self.store.to_transfer(row)
        bank = self.store.get_bank_account(transfer.bank_account_id)
        try:
            if bank is None:
                raise FundingError("unknown_account", "bank account no longer exists", 409)
            self._usable_bank(bank.account_id, transfer.direction)
            self._check_amount(transfer.direction, transfer.amount_cents)
            if transfer.direction == Direction.WITHDRAWAL:
                self._check_cash(transfer.amount_cents)
        except FundingError as exc:
            self.store.audit(actor, "funding.confirm", "refused", transfer_id, code=exc.code)
            raise

        # Claim the transfer (compare-and-set) and book the money as in transit
        # *before* calling the provider, so a double confirm can't send twice.
        with self.store.engine.begin() as conn:
            if transfer.direction == Direction.WITHDRAWAL:
                self._check_daily(conn, 0)  # this transfer is already counted
            claimed = self.store.update_transfer(
                conn, transfer_id, TransferStatus.AWAITING_CONFIRMATION,
                status=TransferStatus.SUBMITTED.value, challenge_hash=None)
            if not claimed:
                raise FundingError("not_awaiting_confirmation", "transfer changed meanwhile", 409)
            self._post_submit(conn, transfer)
            self.store.audit(actor, "funding.confirm", "ok", transfer_id, conn=conn,
                             amount=format_cents(transfer.amount_cents),
                             direction=transfer.direction.value)

        submitted = self.store.get_transfer(transfer_id)
        assert submitted is not None and bank is not None
        try:
            result = self.provider.submit(submitted, bank)
        except Exception as exc:  # noqa: BLE001
            # We don't know whether money moved. Leave it SUBMITTED for a human.
            logger.error(f"Funding provider error for {transfer_id}: {exc}")
            with self.store.engine.begin() as conn:
                self.store.update_transfer(conn, transfer_id, TransferStatus.SUBMITTED,
                                           failure_reason=f"provider error, check manually: {exc}")
                self.store.audit("engine", "funding.provider.submit", "error", transfer_id,
                                 conn=conn, error=str(exc))
            self._sync_flows()
            return self.store.get_transfer(transfer_id)  # type: ignore[return-value]
        return self._apply(submitted, result, actor="engine")

    # ── cancel / expire / poll / operator actions ───────────

    def cancel(self, transfer_id: str, actor: str) -> Transfer:
        with self.store.engine.begin() as conn:
            if not self.store.update_transfer(conn, transfer_id,
                                              TransferStatus.AWAITING_CONFIRMATION,
                                              status=TransferStatus.CANCELLED.value,
                                              challenge_hash=None):
                raise FundingError("not_cancellable",
                                   "only transfers awaiting confirmation can be cancelled", 409)
            self.store.audit(actor, "funding.cancel", "ok", transfer_id, conn=conn)
        return self.store.get_transfer(transfer_id)  # type: ignore[return-value]

    def expire_stale(self) -> int:
        now = self._now()
        n = 0
        stale = self.store.list_transfers(limit=100,
                                          statuses=[TransferStatus.AWAITING_CONFIRMATION])
        with self.store.engine.begin() as conn:
            for t in stale:
                due = t.challenge_expires_at is not None and t.challenge_expires_at <= now
                if due and self.store.update_transfer(conn, t.transfer_id,
                                                      TransferStatus.AWAITING_CONFIRMATION,
                                                      status=TransferStatus.EXPIRED.value,
                                                      challenge_hash=None):
                    n += 1
                    self.store.audit("engine", "funding.expire", "ok", t.transfer_id, conn=conn)
        return n

    def refresh(self) -> None:
        """Poll the provider for in-flight transfers. Call once per engine cycle."""
        self.expire_stale()
        for t in self.store.list_transfers(limit=100, statuses=[TransferStatus.SUBMITTED]):
            try:
                self._apply(t, self.provider.poll(t), actor="engine")
            except Exception as exc:  # noqa: BLE001
                logger.error(f"Funding poll failed for {t.transfer_id}: {exc}")
        self._sync_flows()

    def mark_settled(self, transfer_id: str, actor: str = "cli") -> Transfer:
        """Operator: the manual transfer arrived."""
        t = self._submitted(transfer_id)
        return self._apply(t, ProviderResult(ProviderState.SETTLED, t.provider_ref), actor=actor,
                           settled_by="manual")

    def settle_from_broker(self, transfer_id: str, activity_id: str,
                           actor: str = "matcher") -> Transfer:
        """The broker's cash history shows this transfer arrived (funding/matcher.py)."""
        t = self._submitted(transfer_id)
        return self._apply(t, ProviderResult(ProviderState.SETTLED, t.provider_ref), actor=actor,
                           settled_by="auto", matched_activity_id=activity_id)

    def record_external(self, direction: Direction, cents: int, activity_id: str,
                        at: datetime, actor: str = "matcher") -> Transfer:
        """
        Book cash that moved at the broker without a request in the app, as an
        already-settled transfer from/to ``bank:external``. ``_sync_flows`` then
        tells the engine, so the P&L baseline moves (a deposit isn't profit).
        Idempotent per broker activity.
        """
        tid = f"tr_ext_{hashlib.sha256(activity_id.encode()).hexdigest()[:16]}"
        existing = self.store.get_transfer(tid)
        if existing is not None:
            return existing
        now = self._now()
        signed = cents if direction == Direction.DEPOSIT else -cents
        with self.store.engine.begin() as conn:
            self.store.insert_transfer(conn, {
                "transfer_id": tid, "direction": direction.value, "amount_cents": cents,
                "currency": self.currency, "bank_account_id": "external",
                "status": TransferStatus.SETTLED.value, "idempotency_key": f"ext_{tid}",
                "confirm_attempts": 0, "provider": "external", "requested_via": "broker",
                "settled_by": "auto", "matched_activity_id": activity_id,
                "created_at": at, "updated_at": now,
            })
            self.store.post(conn, f"{tid}:external", [("bank:external", -signed),
                                                      ("cash", signed)], tid, "external cash")
            self.store.audit(actor, "funding.external", "ok", tid, conn=conn,
                             activity_id=activity_id, amount=format_cents(cents),
                             direction=direction.value, settled_by="auto")
        logger.warning(f"Funding: unrequested {direction.value} of {format_cents(cents)} "
                       f"recorded from broker activity ({tid})")
        self._sync_flows()
        return self.store.get_transfer(tid)  # type: ignore[return-value]

    def mark_failed(self, transfer_id: str, reason: str, actor: str = "cli") -> Transfer:
        t = self._submitted(transfer_id)
        return self._apply(t, ProviderResult(ProviderState.FAILED, t.provider_ref, reason),
                           actor=actor)

    # ── reporting ───────────────────────────────────────────

    def summary(self) -> dict[str, Any]:
        bal = self.store.balances()
        start_of_day = self._now().replace(hour=0, minute=0, second=0, microsecond=0)
        with self.store.engine.connect() as conn:
            withdrawn_today = self.store.withdrawn_since(conn, start_of_day)
        return {
            "currency": self.currency,
            "provider": self.provider.name,
            "manual_url": self.provider.manual_url,
            "available_to_withdraw": max(0.0, self._available_cents() / 100.0),
            "pending_deposits": bal.get("transit:deposit", 0) / 100.0,
            "pending_withdrawals": bal.get("transit:withdrawal", 0) / 100.0,
            "net_deposited": bal.get("cash", 0) / 100.0,
            "withdrawn_today": withdrawn_today / 100.0,
            "limits": self.limits.as_dict(),
        }

    def flows(self, since: datetime | None = None) -> list[Flow]:
        """Cash flows for P&L analytics (same timing rules as ``on_flow``)."""
        out = []
        for t in self.store.list_transfers(
                limit=10_000, statuses=[TransferStatus.SETTLED, TransferStatus.SUBMITTED]):
            if t.direction == Direction.DEPOSIT and t.status != TransferStatus.SETTLED:
                continue
            at = t.updated_at if t.direction == Direction.DEPOSIT else t.created_at
            if since is None or at >= since:
                out.append(Flow(at, t.signed_cents / 100.0))
        return out

    def _desired_flows(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for t in self.store.list_transfers(
                limit=10_000, statuses=[TransferStatus.SETTLED, TransferStatus.SUBMITTED]):
            if t.direction == Direction.WITHDRAWAL or t.status == TransferStatus.SETTLED:
                out[t.transfer_id] = t.signed_cents
        return out

    def _sync_flows(self) -> None:
        desired = self._desired_flows()
        for tid in set(desired) | set(self._applied):
            delta = desired.get(tid, 0) - self._applied.get(tid, 0)
            if delta == 0:
                continue
            self._applied[tid] = desired.get(tid, 0)
            if self._on_flow is not None:
                t = self.store.get_transfer(tid)
                try:
                    self._on_flow(delta / 100.0, t)  # type: ignore[arg-type]
                except Exception as exc:  # noqa: BLE001
                    logger.error(f"Funding on_flow hook failed: {exc}")

    # ── internals ───────────────────────────────────────────

    def _usable_bank(self, account_id: str, d: Direction) -> BankAccount:
        bank = self.store.get_bank_account(account_id)
        if bank is None or not bank.active:
            raise FundingError("unknown_account", "no such active bank account", 404)
        if d == Direction.WITHDRAWAL and self._now() < bank.withdrawals_allowed_from:
            raise FundingError(
                "cooling_off",
                f"withdrawals to this account are allowed from "
                f"{bank.withdrawals_allowed_from:%Y-%m-%d %H:%M} UTC", 403)
        return bank

    def _check_amount(self, d: Direction, cents: int) -> None:
        cap = (self.limits.max_deposit_cents if d == Direction.DEPOSIT
               else self.limits.max_withdrawal_cents)
        if cents > cap:
            raise FundingError("over_limit",
                               f"{d.value} limit is {format_cents(cap)} per transfer")

    def _check_daily(self, conn: Any, cents: int) -> None:
        start_of_day = self._now().replace(hour=0, minute=0, second=0, microsecond=0)
        used = self.store.withdrawn_since(conn, start_of_day)
        if used + cents > self.limits.max_daily_withdrawal_cents:
            raise FundingError(
                "daily_limit",
                f"daily withdrawal limit is {format_cents(self.limits.max_daily_withdrawal_cents)}"
                f"; {format_cents(used)} already used today")

    def _available_cents(self) -> int:
        """Broker cash minus withdrawals still in transit (manual provider leaves cash untouched)."""
        cash_cents = int(round(self._cash() * 100))
        in_transit = self.store.balances().get("transit:withdrawal", 0)
        if self.provider.name == "simulated":
            in_transit = 0  # simulated withdrawals already left the broker's cash
        return cash_cents - in_transit

    def _check_cash(self, cents: int) -> None:
        avail = self._available_cents()
        if cents > avail:
            raise FundingError("insufficient_cash",
                               f"only {format_cents(max(avail, 0))} cash is available")

    def _submitted(self, transfer_id: str) -> Transfer:
        t = self.store.get_transfer(transfer_id)
        if t is None:
            raise FundingError("unknown_transfer", "no such transfer", 404)
        if t.status != TransferStatus.SUBMITTED:
            raise FundingError("not_submitted", f"transfer is {t.status.value}", 409)
        return t

    def _post_submit(self, conn: Any, t: Transfer) -> None:
        if t.direction == Direction.DEPOSIT:
            entries = [(f"bank:{t.bank_account_id}", -t.amount_cents),
                       ("transit:deposit", t.amount_cents)]
        else:
            entries = [("cash", -t.amount_cents), ("transit:withdrawal", t.amount_cents)]
        self.store.post(conn, f"{t.transfer_id}:submit", entries, t.transfer_id, "submitted")

    def _apply(self, t: Transfer, result: ProviderResult, actor: str,
               **extra: Any) -> Transfer:
        """``extra``: more columns written with a settle (settled_by, matched_activity_id)."""
        if result.state == ProviderState.PENDING:
            if result.ref and result.ref != t.provider_ref:
                with self.store.engine.begin() as conn:
                    self.store.update_transfer(conn, t.transfer_id, TransferStatus.SUBMITTED,
                                               provider_ref=result.ref)
            self._sync_flows()
            return self.store.get_transfer(t.transfer_id)  # type: ignore[return-value]

        settled = result.state == ProviderState.SETTLED
        with self.store.engine.begin() as conn:
            if not self.store.update_transfer(
                    conn, t.transfer_id, TransferStatus.SUBMITTED,
                    status=(TransferStatus.SETTLED if settled else TransferStatus.FAILED).value,
                    provider_ref=result.ref or t.provider_ref,
                    failure_reason=None if settled else (result.reason or "failed"),
                    **(extra if settled else {})):
                return self.store.get_transfer(t.transfer_id)  # type: ignore[return-value]
            transit = "transit:deposit" if t.direction == Direction.DEPOSIT else "transit:withdrawal"
            if settled:
                dest = "cash" if t.direction == Direction.DEPOSIT else f"bank:{t.bank_account_id}"
                entries = [(transit, -t.amount_cents), (dest, t.amount_cents)]
            else:  # undo the submit posting
                src = f"bank:{t.bank_account_id}" if t.direction == Direction.DEPOSIT else "cash"
                entries = [(transit, -t.amount_cents), (src, t.amount_cents)]
            self.store.post(conn, f"{t.transfer_id}:{'settle' if settled else 'fail'}",
                            entries, t.transfer_id, "settled" if settled else "failed")
            self.store.audit(actor, "funding.settle" if settled else "funding.fail", "ok",
                             t.transfer_id, conn=conn, reason=result.reason,
                             **(extra if settled else {}))
        final = self.store.get_transfer(t.transfer_id)
        assert final is not None
        logger.warning(f"Funding: {t.direction.value} {format_cents(t.amount_cents)} "
                       f"{final.status.value} ({t.transfer_id})")
        self._sync_flows()
        return final
