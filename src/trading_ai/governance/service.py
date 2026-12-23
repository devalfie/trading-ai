"""
GovernanceService: the promotion workflow.

    request  (control scope)  gates for the next stage must all pass; snapshot stored
    approve  (control scope)  the caller echoes request_id and to_stage, so a stale
                              screen can't approve a different step; gates are checked
                              again at approval time; then stage moves (compare-and-set)
    reject   (control scope)  closes the request, stage unchanged
    demote   (control scope)  manual, any lower stage, immediate (the safe direction)
    check_breaches()          automatic demotion on a policy breach, for the engine loop

Every action is written to the hash-chained audit log and, where it changes what
the engine may do, sent as a phone alert. Nothing here changes the account mode:
a live-stage strategy on a paper account still trades paper.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from loguru import logger

from trading_ai.governance.gates import GateResult, all_passed, evaluate
from trading_ai.governance.lifecycle import Stage, capped_budget, mode_for, parse_stage, seed_stage
from trading_ai.governance.policy import PromotionPolicy
from trading_ai.governance.proof import Verdict, assess
from trading_ai.governance.record import StrategyRecord
from trading_ai.governance.store import GovernanceStore, PromotionRequest, StrategyState
from trading_ai.strategies.base import StrategyMode


class RecordSource(Protocol):
    def record(self, strategy_id: str, since: datetime, now: datetime) -> StrategyRecord: ...


class GovernanceError(Exception):
    def __init__(self, message: str, code: str, http_status: int = 409,
                 gates: list[GateResult] | None = None) -> None:
        super().__init__(message)
        self.message, self.code, self.http_status, self.gates = message, code, http_status, gates or []


@dataclass(frozen=True)
class Demotion:
    strategy_id: str
    from_stage: Stage
    to_stage: Stage
    reason: str


def _now() -> datetime:
    return datetime.now(UTC)


class GovernanceService:
    def __init__(self, store: GovernanceStore, policy: PromotionPolicy, records: RecordSource,
                 specs: Mapping[str, Any] | None = None, audit: Any = None,
                 notify: Callable[[str, str], None] | None = None,
                 clock: Callable[[], datetime] = _now,
                 proof: Callable[[], Verdict] | None = None) -> None:
        self.store, self.policy, self.records = store, policy, records
        self.specs = dict(specs or {})     # strategy_id -> StrategySpec (id, mode, enabled, capital_budget)
        self._audit, self._notify, self.clock = audit, notify, clock
        self._lock = threading.RLock()
        self._proof = proof or (lambda: assess(store.engine))

    # ── setup ───────────────────────────────────────────────
    def sync(self) -> list[str]:
        """Seed strategies from strategies.yaml that governance hasn't seen. Returns the new ids."""
        now, added = self.clock(), []
        for sid, spec in self.specs.items():
            stage = seed_stage(getattr(spec, "mode", StrategyMode.SHADOW), getattr(spec, "enabled", True))
            if self.store.seed(sid, stage, now):
                added.append(sid)
                self._record("system", "governance.seed", sid, stage=stage.value)
        return added

    # ── engine helpers (wiring) ─────────────────────────────
    def stage_of(self, strategy_id: str) -> Stage | None:
        st = self.store.state(strategy_id)
        return st.stage if st else None

    def mode_for(self, strategy_id: str) -> StrategyMode | None:
        """Mode the router should use; None = don't run. Unknown strategies stay in shadow."""
        st = self.store.state(strategy_id)
        return mode_for(st.stage) if st else StrategyMode.SHADOW

    def budget_for(self, strategy_id: str, budget: float) -> float:
        st = self.store.state(strategy_id)
        return capped_budget(st.stage, budget, self.policy.live_small_cap) if st else budget

    # ── reads ───────────────────────────────────────────────
    def _state(self, strategy_id: str) -> StrategyState:
        st = self.store.state(strategy_id)
        if st is None:
            raise GovernanceError(f"unknown strategy {strategy_id!r}", "unknown_strategy", 404)
        return st

    def _evaluate(self, st: StrategyState, target: Stage | None = None) -> tuple[Stage | None, list[GateResult]]:
        target = target or st.stage.next()
        if target is None:
            return None, []
        rules = self.policy.gates_for(target)
        gates = []
        if rules:
            record = self.records.record(st.strategy_id, st.entered_at, self.clock())
            gates = evaluate(record, rules)
        if target.is_live:           # not configurable: see governance/proof.py
            gates.append(self._proof_gate(bool(rules)))
        return target, gates

    def _proof_gate(self, has_rules: bool) -> GateResult:
        verdict = self._proof()
        reasons = verdict.reasons
        if not has_rules:    # an emptied rule list must not make the step easier
            reasons = ["No rules are set for this step in promotion.yaml.", *reasons]
        passed = verdict.passed and has_rules
        total = len(verdict.checks)
        return GateResult(
            name="real_money_proof", label="Proven to beat cash and a share fund in pounds",
            value=float(sum(c.passed for c in verdict.checks)), required=float(total),
            comparison="gte", unit="count", passed=passed,
            note=None if passed else " ".join(reasons))

    def _open_request(self, strategy_id: str) -> PromotionRequest | None:
        self.expire_requests()
        reqs = self.store.pending(strategy_id)
        return reqs[-1] if reqs else None

    def view(self, strategy_id: str) -> dict[str, Any]:
        st = self._state(strategy_id)
        nxt, gates = self._evaluate(st)
        req = self._open_request(strategy_id)
        spec = self.specs.get(strategy_id)
        cap = self.policy.live_small_cap if st.stage is Stage.LIVE_SMALL or nxt is Stage.LIVE_SMALL else None
        return {
            "id": strategy_id,
            "name": strategy_id,
            "kind": getattr(spec, "kind", None),
            "stage": st.stage.value,
            "stage_label": st.stage.label,
            "entered_at": st.entered_at,
            "next_stage": nxt.value if nxt else None,
            "capital_cap": cap,
            "gates_passed": sum(g.passed for g in gates),
            "gates_total": len(gates),
            "configured": strategy_id in self.specs,
            "request": request_dict(req) if req else None,
        }

    def strategies(self) -> list[dict[str, Any]]:
        return [self.view(sid) for sid in sorted(self.store.states())]

    def gates(self, strategy_id: str) -> dict[str, Any]:
        st = self._state(strategy_id)
        nxt, gates = self._evaluate(st)
        return {"strategy_id": strategy_id, "stage": st.stage.value,
                "next_stage": nxt.value if nxt else None,
                "gates": [g.to_dict() for g in gates],
                "ready": nxt is not None and all_passed(gates)}

    # ── workflow ────────────────────────────────────────────
    def request_promotion(self, strategy_id: str, actor: str) -> PromotionRequest:
        with self._lock:
            st = self._state(strategy_id)
            nxt, gates = self._evaluate(st)
            if nxt is None:
                raise GovernanceError(f"{strategy_id} is already at the top stage", "top_stage")
            if not all_passed(gates):
                failed = ", ".join(g.label for g in gates if not g.passed)
                self._record(actor, "governance.request", strategy_id, result="refused",
                             to_stage=nxt.value, failed=failed)
                raise GovernanceError(f"gates not met for {nxt.label}: {failed}", "gates_not_met",
                                      gates=gates)
            now = self.clock()
            req = self.store.add_request(strategy_id, st.stage, nxt, now, now + self.policy.request_ttl,
                                         actor, [g.to_dict() for g in gates])
            self._record(actor, "governance.request", strategy_id, request_id=req.request_id,
                         from_stage=st.stage.value, to_stage=nxt.value)
            self._alert(f"Promotion requested: {strategy_id}",
                        f"{st.stage.label} → {nxt.label}. Approve or reject in the app.")
            return req

    def _pending_for(self, strategy_id: str, request_id: str, to_stage: str) -> PromotionRequest:
        self.expire_requests()
        req = self.store.request(request_id)
        if req is None or req.strategy_id != strategy_id:
            raise GovernanceError("no such promotion request for this strategy", "unknown_request", 404)
        if req.status != "pending":
            raise GovernanceError(f"this request is already {req.status}", f"request_{req.status}")
        try:
            target = parse_stage(to_stage)
        except ValueError as exc:
            raise GovernanceError(str(exc), "bad_stage", 422) from None
        if target is not req.to_stage:
            raise GovernanceError(f"confirmation mismatch: request is for {req.to_stage.value}, "
                                  f"not {target.value}", "confirm_mismatch", 422)
        return req

    def approve(self, strategy_id: str, request_id: str, to_stage: str, actor: str,
                reason: str | None = None) -> dict[str, Any]:
        with self._lock:
            req = self._pending_for(strategy_id, request_id, to_stage)
            st = self._state(strategy_id)
            if st.stage is not req.from_stage:
                self.store.decide(request_id, "superseded", self.clock(), actor, "stage changed since request")
                raise GovernanceError(f"{strategy_id} is now at {st.stage.value}; request is stale",
                                      "stale_request")
            _, gates = self._evaluate(st, req.to_stage)
            if not all_passed(gates):     # the record can get worse between request and approval
                failed = ", ".join(g.label for g in gates if not g.passed)
                self._record(actor, "governance.approve", strategy_id, result="refused",
                             request_id=request_id, failed=failed)
                raise GovernanceError(f"gates no longer met: {failed}", "gates_not_met", gates=gates)
            now = self.clock()
            with self.store.engine.begin() as conn:
                if not self.store.decide(request_id, "approved", now, actor, reason, conn=conn):
                    raise GovernanceError("request was decided by someone else", "request_decided")
                if not self.store.move(strategy_id, req.from_stage, req.to_stage, "promote", now, actor,
                                       reason, request_id, conn=conn):
                    raise GovernanceError("stage changed while approving", "stale_request")
            self._record(actor, "governance.approve", strategy_id, request_id=request_id,
                         from_stage=req.from_stage.value, to_stage=req.to_stage.value,
                         gates=[g.to_dict() for g in gates])
            extra = ""
            if req.to_stage is Stage.LIVE_SMALL:
                extra = f" Capped at {self.policy.live_small_cap:.0%} of equity."
            self._alert(f"Promoted: {strategy_id}", f"{req.from_stage.label} → {req.to_stage.label}.{extra}")
            return self.view(strategy_id)

    def reject(self, strategy_id: str, request_id: str, to_stage: str, actor: str,
               reason: str | None = None) -> dict[str, Any]:
        with self._lock:
            req = self._pending_for(strategy_id, request_id, to_stage)
            if not self.store.decide(request_id, "rejected", self.clock(), actor, reason):
                raise GovernanceError("request was decided by someone else", "request_decided")
            self._record(actor, "governance.reject", strategy_id, request_id=request_id,
                         to_stage=req.to_stage.value, reason=reason)
            return self.view(strategy_id)

    def demote(self, strategy_id: str, actor: str, to_stage: str | None = None,
               reason: str | None = None, *, automatic: bool = False) -> dict[str, Any]:
        with self._lock:
            st = self._state(strategy_id)
            try:
                target = parse_stage(to_stage) if to_stage else st.stage.previous()
            except ValueError as exc:
                raise GovernanceError(str(exc), "bad_stage", 422) from None
            if target is None or target.rank >= st.stage.rank:
                raise GovernanceError(f"can only demote to a stage below {st.stage.value}", "not_lower", 422)
            now = self.clock()
            if not self.store.move(strategy_id, st.stage, target, "demote", now, actor, reason):
                raise GovernanceError("stage changed meanwhile; try again", "stale_request")
            for req in self.store.pending(strategy_id):   # an open step-up no longer applies
                self.store.decide(req.request_id, "superseded", now, actor, "strategy demoted")
            self._record(actor, "governance.demote", strategy_id, from_stage=st.stage.value,
                         to_stage=target.value, reason=reason, automatic=automatic)
            self._alert(f"{'Auto-demoted' if automatic else 'Demoted'}: {strategy_id}",
                        f"{st.stage.label} → {target.label}. {reason or ''}".strip())
            return self.view(strategy_id)

    def expire_requests(self) -> int:
        now, n = self.clock(), 0
        for req in self.store.pending():
            if req.expires_at <= now and self.store.decide(req.request_id, "expired", now, "system"):
                n += 1
                self._record("system", "governance.expire", req.strategy_id, request_id=req.request_id)
        return n

    def check_breaches(self) -> list[Demotion]:
        """Demote every strategy whose record breaks its stage's demotion rule. Safe to call often."""
        out: list[Demotion] = []
        now = self.clock()
        for sid, st in self.store.states().items():
            rule = self.policy.demotion.get(st.stage)
            if rule is None:
                continue
            try:
                rec = self.records.record(sid, st.entered_at, now)
            except Exception as exc:  # noqa: BLE001 - one bad record must not stop the others
                logger.error(f"governance: cannot build record for {sid}: {exc}")
                continue
            reason = breach_reason(rec, rule)
            if reason is None:
                continue
            try:
                self.demote(sid, "system:auto-demote", rule.to.value, reason, automatic=True)
                out.append(Demotion(sid, st.stage, rule.to, reason))
            except GovernanceError as exc:
                logger.warning(f"governance: auto-demote of {sid} skipped: {exc.message}")
        return out

    # ── side effects ────────────────────────────────────────
    def _record(self, actor: str, action: str, target: str, result: str = "ok", **detail: Any) -> None:
        if self._audit is not None:
            self._audit.record(actor, action, result, target=target, **detail)

    def _alert(self, title: str, message: str) -> None:
        if self._notify is None:
            return
        try:
            self._notify(title, message)
        except Exception as exc:  # noqa: BLE001 - alerts are best effort
            logger.warning(f"governance alert failed: {exc}")


def breach_reason(rec: StrategyRecord, rule: Any) -> str | None:
    if rule.max_drawdown is not None and rec.max_drawdown() > rule.max_drawdown:
        return f"drawdown {rec.max_drawdown():.1%} above {rule.max_drawdown:.1%}"
    if rule.max_daily_loss is not None and rec.worst_day() > rule.max_daily_loss:
        return f"daily loss {rec.worst_day():.1%} above {rule.max_daily_loss:.1%}"
    if rule.max_tracking_error is not None and len(rec.daily) >= rule.min_days_for_tracking:
        te = rec.tracking_error()
        if te is not None and te > rule.max_tracking_error:
            return f"tracking error vs sim {te:.1%} above {rule.max_tracking_error:.1%}"
    return None


def request_dict(req: PromotionRequest) -> dict[str, Any]:
    return {"request_id": req.request_id, "strategy_id": req.strategy_id,
            "from_stage": req.from_stage.value, "to_stage": req.to_stage.value, "status": req.status,
            "requested_at": req.requested_at, "requested_by": req.requested_by,
            "expires_at": req.expires_at, "decided_at": req.decided_at, "decided_by": req.decided_by,
            "reason": req.reason}
