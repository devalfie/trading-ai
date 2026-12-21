"""
HTTP routes for strategy promotion (router factory; the conductor includes it in api/app.py).

  GET  /api/v1/strategies                              every strategy, stage, gate progress  [read]
  GET  /api/v1/strategies/attribution                  P&L by strategy/symbol/direction      [read]
  GET  /api/v1/strategies/{id}/gates                   each gate: value vs requirement       [read]
  GET  /api/v1/strategies/{id}/history                 stage changes, newest first           [read]
  POST /api/v1/strategies/{id}/promotion/request       ask to step up (gates must pass)      [control]
  POST /api/v1/strategies/{id}/promotion/approve       {"request_id","to_stage"}             [control]
  POST /api/v1/strategies/{id}/promotion/reject        {"request_id","to_stage","reason"}    [control]
  POST /api/v1/strategies/{id}/demote                  {"to_stage"?, "reason"?}              [control]

Approve and reject echo the request's ``to_stage``: that typed-back stage is the
step-up confirmation, so an old screen can't approve a step it isn't showing.
The phone adds biometrics and, for live stages, a typed word before sending.
Errors are ``{"detail": "<plain words>"}`` with 404 / 409 / 422 and an ``X-Error-Code`` header
(``gates_not_met``, ``confirm_mismatch``, ``stale_request``, ...).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from trading_ai.governance.service import GovernanceError, GovernanceService, request_dict

StageName = Literal["research", "shadow", "paper", "live-small", "live-full"]


class GateOut(BaseModel):
    name: str
    label: str
    value: float | None
    required: float
    comparison: Literal["gte", "lte"]
    unit: str
    passed: bool
    note: str | None = None


class RequestOut(BaseModel):
    request_id: str
    strategy_id: str
    from_stage: StageName
    to_stage: StageName
    status: Literal["pending", "approved", "rejected", "expired", "superseded"]
    requested_at: datetime
    requested_by: str
    expires_at: datetime
    decided_at: datetime | None = None
    decided_by: str | None = None
    reason: str | None = None


class StrategyOut(BaseModel):
    id: str
    name: str
    kind: str | None = None
    stage: StageName
    stage_label: str
    entered_at: datetime
    next_stage: StageName | None = None
    capital_cap: float | None = None
    gates_passed: int
    gates_total: int
    configured: bool
    request: RequestOut | None = None


class StrategiesOut(BaseModel):
    strategies: list[StrategyOut]


class GatesOut(BaseModel):
    strategy_id: str
    stage: StageName
    next_stage: StageName | None = None
    gates: list[GateOut]
    ready: bool


class DecisionIn(BaseModel):
    request_id: str = Field(min_length=1, max_length=32)
    to_stage: str = Field(min_length=1, max_length=16)
    reason: str | None = Field(default=None, max_length=500)


class DemoteIn(BaseModel):
    to_stage: str | None = Field(default=None, max_length=16)
    reason: str | None = Field(default=None, max_length=500)


class TransitionOut(BaseModel):
    from_stage: str | None
    to_stage: str
    kind: str
    at: datetime
    actor: str
    reason: str | None = None
    request_id: str | None = None


class HistoryOut(BaseModel):
    strategy_id: str
    transitions: list[TransitionOut]


def _actor(who: Any) -> str:
    if getattr(who, "device_id", None):
        return f"device:{who.device_id} ({who.label})"
    return f"phone-control ({getattr(who, 'label', 'unknown')})"


def _http(exc: GovernanceError) -> HTTPException:
    # Plain-string detail like every other route (the app shows it as is); the
    # machine-readable reason goes in a header.
    return HTTPException(exc.http_status, exc.message, headers={"X-Error-Code": exc.code})


def governance_router(service: GovernanceService, authz: Any,
                      attribution: Any = None) -> APIRouter:
    """
    ``authz`` is the :class:`trading_ai.api.devices.Authorizer`. ``attribution`` is an
    optional zero-arg callable returning the attribution report (``attribute_book``
    bound to the engine and book); without it the attribution route is absent.
    """
    router = APIRouter(prefix="/api/v1/strategies")
    read = authz.require_scope("read")
    control = authz.require_scope("control")

    @router.get("", response_model=StrategiesOut)
    def list_strategies(request: Request) -> StrategiesOut:
        read(request)
        return StrategiesOut(strategies=[StrategyOut(**v) for v in service.strategies()])

    if attribution is not None:
        @router.get("/attribution")
        def get_attribution(request: Request) -> dict[str, Any]:
            read(request)
            return dict(attribution())

    @router.get("/{strategy_id}/gates", response_model=GatesOut)
    def get_gates(strategy_id: str, request: Request) -> GatesOut:
        read(request)
        try:
            return GatesOut(**service.gates(strategy_id))
        except GovernanceError as exc:
            raise _http(exc) from exc

    @router.get("/{strategy_id}/history", response_model=HistoryOut)
    def get_history(strategy_id: str, request: Request) -> HistoryOut:
        read(request)
        if service.stage_of(strategy_id) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown strategy",
                                headers={"X-Error-Code": "unknown_strategy"})
        rows = service.store.transitions(strategy_id)
        return HistoryOut(strategy_id=strategy_id, transitions=[TransitionOut(**r) for r in rows])

    # Auth as a dependency on writes, so a caller without the control scope gets 401/403
    # before the body is validated.
    @router.post("/{strategy_id}/promotion/request", response_model=RequestOut)
    def request_promotion(strategy_id: str, who: Any = Depends(control)) -> RequestOut:
        try:
            return RequestOut(**request_dict(service.request_promotion(strategy_id, _actor(who))))
        except GovernanceError as exc:
            raise _http(exc) from exc

    @router.post("/{strategy_id}/promotion/approve", response_model=StrategyOut)
    def approve(strategy_id: str, body: DecisionIn, who: Any = Depends(control)) -> StrategyOut:
        try:
            return StrategyOut(**service.approve(strategy_id, body.request_id, body.to_stage,
                                                 _actor(who), body.reason))
        except GovernanceError as exc:
            raise _http(exc) from exc

    @router.post("/{strategy_id}/promotion/reject", response_model=StrategyOut)
    def reject(strategy_id: str, body: DecisionIn, who: Any = Depends(control)) -> StrategyOut:
        try:
            return StrategyOut(**service.reject(strategy_id, body.request_id, body.to_stage,
                                                _actor(who), body.reason))
        except GovernanceError as exc:
            raise _http(exc) from exc

    @router.post("/{strategy_id}/demote", response_model=StrategyOut)
    def demote(strategy_id: str, body: DemoteIn, who: Any = Depends(control)) -> StrategyOut:
        try:
            return StrategyOut(**service.demote(strategy_id, _actor(who), body.to_stage, body.reason))
        except GovernanceError as exc:
            raise _http(exc) from exc

    return router
