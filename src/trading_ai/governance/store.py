"""
Durable lifecycle state (schema v8).

governance_strategies    one row per strategy: current stage, since when, who moved it
governance_requests      promotion requests: pending → approved | rejected | expired | superseded
governance_transitions   every stage change (promote, demote, seed), newest last

Own MetaData, created with ``create_all`` on first use; ``_v8_governance`` is
the registered migration step so a database records that it has these tables
(the steward adds ``8: _v8`` to ``storage/migrations.py``).

Status changes are conditional UPDATEs (``WHERE status = 'pending'``), so two
phones approving and rejecting the same request at once can't both win.
"""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    Column,
    DateTime,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    and_,
    select,
    update,
)
from sqlalchemy.engine import Connection, Engine

from trading_ai.governance.lifecycle import Stage, parse_stage

metadata = MetaData()


def _ts(name: str, nullable: bool = True) -> Column:  # type: ignore[type-arg]
    return Column(name, DateTime(timezone=True), nullable=nullable)


strategies_table = Table(
    "governance_strategies", metadata,
    Column("strategy_id", String(64), primary_key=True),
    Column("stage", String(16), nullable=False),
    _ts("entered_at", nullable=False),
    _ts("updated_at", nullable=False),
    Column("updated_by", String(128), nullable=False),
)

requests_table = Table(
    "governance_requests", metadata,
    Column("request_id", String(32), primary_key=True),
    Column("strategy_id", String(64), nullable=False, index=True),
    Column("from_stage", String(16), nullable=False),
    Column("to_stage", String(16), nullable=False),
    Column("status", String(16), nullable=False, index=True),
    _ts("requested_at", nullable=False),
    Column("requested_by", String(128), nullable=False),
    _ts("expires_at", nullable=False),
    _ts("decided_at"),
    Column("decided_by", String(128)),
    Column("reason", Text),
    Column("gates_json", Text, nullable=False, default="[]"),   # gate snapshot at request time
)

transitions_table = Table(
    "governance_transitions", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("strategy_id", String(64), nullable=False, index=True),
    Column("from_stage", String(16)),
    Column("to_stage", String(16), nullable=False),
    Column("kind", String(16), nullable=False),        # seed | promote | demote
    _ts("at", nullable=False),
    Column("actor", String(128), nullable=False),
    Column("reason", Text),
    Column("request_id", String(32)),
)


def _v8_governance(conn: Connection) -> None:
    """Migration step v7 → v8: create the governance tables (idempotent)."""
    metadata.create_all(conn, checkfirst=True)


def _aware(ts: datetime | None) -> datetime | None:
    if ts is None:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)  # SQLite drops the zone


@dataclass(frozen=True)
class StrategyState:
    strategy_id: str
    stage: Stage
    entered_at: datetime
    updated_by: str


@dataclass(frozen=True)
class PromotionRequest:
    request_id: str
    strategy_id: str
    from_stage: Stage
    to_stage: Stage
    status: str
    requested_at: datetime
    requested_by: str
    expires_at: datetime
    decided_at: datetime | None = None
    decided_by: str | None = None
    reason: str | None = None
    gates: tuple[dict[str, Any], ...] = ()


def _state(r: Any) -> StrategyState:
    return StrategyState(r["strategy_id"], parse_stage(r["stage"]), _aware(r["entered_at"]),  # type: ignore[arg-type]
                         r["updated_by"])


def _request(r: Any) -> PromotionRequest:
    return PromotionRequest(
        request_id=r["request_id"], strategy_id=r["strategy_id"],
        from_stage=parse_stage(r["from_stage"]), to_stage=parse_stage(r["to_stage"]),
        status=r["status"], requested_at=_aware(r["requested_at"]),  # type: ignore[arg-type]
        requested_by=r["requested_by"], expires_at=_aware(r["expires_at"]),  # type: ignore[arg-type]
        decided_at=_aware(r["decided_at"]), decided_by=r["decided_by"], reason=r["reason"],
        gates=tuple(json.loads(r["gates_json"] or "[]")),
    )


class GovernanceStore:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def create_tables(self) -> None:
        metadata.create_all(self.engine)

    # ── strategies ──────────────────────────────────────────
    def states(self) -> dict[str, StrategyState]:
        with self.engine.connect() as conn:
            rows = conn.execute(select(strategies_table)).mappings().all()
        return {r["strategy_id"]: _state(r) for r in rows}

    def state(self, strategy_id: str) -> StrategyState | None:
        with self.engine.connect() as conn:
            r = conn.execute(select(strategies_table).where(
                strategies_table.c.strategy_id == strategy_id)).mappings().first()
        return _state(r) if r else None

    def seed(self, strategy_id: str, stage: Stage, now: datetime, actor: str = "system:seed") -> bool:
        """Insert a strategy at ``stage`` unless it is already known. True if inserted."""
        with self.engine.begin() as conn:
            exists = conn.execute(select(strategies_table.c.strategy_id).where(
                strategies_table.c.strategy_id == strategy_id)).first()
            if exists:
                return False
            conn.execute(strategies_table.insert().values(
                strategy_id=strategy_id, stage=stage.value, entered_at=now, updated_at=now, updated_by=actor))
            self._transition(conn, strategy_id, None, stage, "seed", now, actor, "first seen in strategies.yaml")
            return True

    def move(self, strategy_id: str, expected: Stage, to: Stage, kind: str, now: datetime, actor: str,
             reason: str | None = None, request_id: str | None = None,
             conn: Connection | None = None) -> bool:
        """Change stage only if it is still ``expected`` (compare-and-set). True if moved."""
        def run(c: Connection) -> bool:
            res = c.execute(update(strategies_table).where(and_(
                strategies_table.c.strategy_id == strategy_id,
                strategies_table.c.stage == expected.value,
            )).values(stage=to.value, entered_at=now, updated_at=now, updated_by=actor))
            if res.rowcount != 1:
                return False
            self._transition(c, strategy_id, expected, to, kind, now, actor, reason, request_id)
            return True

        if conn is not None:
            return run(conn)
        with self.engine.begin() as c:
            return run(c)

    def transitions(self, strategy_id: str, limit: int = 50) -> list[dict[str, Any]]:
        q = (select(transitions_table).where(transitions_table.c.strategy_id == strategy_id)
             .order_by(transitions_table.c.id.desc()).limit(limit))
        with self.engine.connect() as conn:
            return [dict(r._mapping) for r in conn.execute(q)]

    @staticmethod
    def _transition(conn: Connection, strategy_id: str, frm: Stage | None, to: Stage, kind: str,
                    now: datetime, actor: str, reason: str | None, request_id: str | None = None) -> None:
        conn.execute(transitions_table.insert().values(
            strategy_id=strategy_id, from_stage=frm.value if frm else None, to_stage=to.value,
            kind=kind, at=now, actor=actor, reason=reason, request_id=request_id))

    # ── requests ────────────────────────────────────────────
    def add_request(self, strategy_id: str, frm: Stage, to: Stage, now: datetime, expires_at: datetime,
                    actor: str, gates: list[dict[str, Any]]) -> PromotionRequest:
        rid = "pr_" + secrets.token_hex(8)
        with self.engine.begin() as conn:
            # One open request per strategy: a new one replaces any older pending one.
            conn.execute(update(requests_table).where(and_(
                requests_table.c.strategy_id == strategy_id, requests_table.c.status == "pending",
            )).values(status="superseded", decided_at=now, decided_by=actor))
            conn.execute(requests_table.insert().values(
                request_id=rid, strategy_id=strategy_id, from_stage=frm.value, to_stage=to.value,
                status="pending", requested_at=now, requested_by=actor, expires_at=expires_at,
                gates_json=json.dumps(gates, default=str)))
        req = self.request(rid)
        assert req is not None
        return req

    def request(self, request_id: str) -> PromotionRequest | None:
        with self.engine.connect() as conn:
            r = conn.execute(select(requests_table).where(
                requests_table.c.request_id == request_id)).mappings().first()
        return _request(r) if r else None

    def pending(self, strategy_id: str | None = None) -> list[PromotionRequest]:
        q = select(requests_table).where(requests_table.c.status == "pending")
        if strategy_id is not None:
            q = q.where(requests_table.c.strategy_id == strategy_id)
        with self.engine.connect() as conn:
            return [_request(r) for r in conn.execute(q.order_by(requests_table.c.requested_at)).mappings()]

    def decide(self, request_id: str, status: str, now: datetime, actor: str, reason: str | None = None,
               conn: Connection | None = None) -> bool:
        """pending → ``status``; False if it was no longer pending."""
        stmt = update(requests_table).where(and_(
            requests_table.c.request_id == request_id, requests_table.c.status == "pending",
        )).values(status=status, decided_at=now, decided_by=actor, reason=reason)
        if conn is not None:
            return bool(conn.execute(stmt).rowcount == 1)
        with self.engine.begin() as c:
            return bool(c.execute(stmt).rowcount == 1)
