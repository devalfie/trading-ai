"""
HTTP routes for bounded limits (router factory; the conductor includes it in api/app.py).

  GET    /api/v1/controls/limits                 every limit: ceiling, value, pending   [read]
  POST   /api/v1/controls/limits                 {"changes": {field: value}}            [control]
  DELETE /api/v1/controls/limits/pending/{field} cancel a pending loosen                [control]

Tightening applies at once; loosening is scheduled (``loosen_delay_minutes``) and can be
cancelled until then. Values above the ``.env`` ceiling are refused with 422.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from trading_ai.controls.bounded import BoundedLimits, ControlsError


class PendingOut(BaseModel):
    value: float
    effective_at: datetime | None
    requested_by: str | None = None


class LimitOut(BaseModel):
    field: str
    label: str
    unit: Literal["money", "ratio", "count"]
    description: str
    ceiling: float
    value: float
    pending: PendingOut | None = None


class LimitsOut(BaseModel):
    limits: list[LimitOut]
    loosen_delay_minutes: int


class LimitsIn(BaseModel):
    changes: dict[str, float] = Field(min_length=1, max_length=16)


class ChangeOut(BaseModel):
    field: str
    old: float
    new: float
    state: Literal["applied", "pending", "unchanged"]
    effective_at: datetime | None = None


class ChangesOut(BaseModel):
    changes: list[ChangeOut]
    limits: list[LimitOut]


def _actor(who: Any) -> str:
    if getattr(who, "device_id", None):
        return f"device:{who.device_id} ({who.label})"
    return f"phone-control ({getattr(who, 'label', 'unknown')})"


def controls_router(bounded: BoundedLimits, authz: Any) -> APIRouter:
    """``authz`` is the :class:`trading_ai.api.devices.Authorizer`."""
    router = APIRouter(prefix="/api/v1/controls/limits")
    read = authz.require_scope("read")
    control = authz.require_scope("control")

    def _limits() -> list[LimitOut]:
        return [LimitOut(**d) for d in bounded.describe()]

    @router.get("", response_model=LimitsOut)
    def get_limits(request: Request) -> LimitsOut:
        read(request)
        bounded.tick()
        return LimitsOut(limits=_limits(), loosen_delay_minutes=int(bounded.loosen_delay.total_seconds() // 60))

    @router.post("", response_model=ChangesOut)
    def change_limits(body: LimitsIn, who: Any = Depends(control)) -> ChangesOut:
        # Auth as a dependency, so a caller without the control token gets 401/403
        # before the body is validated (no probing the schema without a token).
        try:
            results = bounded.request(body.changes, actor=_actor(who))
        except ControlsError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
        return ChangesOut(
            changes=[ChangeOut(field=r.field, old=r.old, new=r.new, state=r.state,  # type: ignore[arg-type]
                               effective_at=r.effective_at) for r in results],
            limits=_limits(),
        )

    @router.delete("/pending/{field}", status_code=status.HTTP_204_NO_CONTENT)
    def cancel(field: str, who: Any = Depends(control)) -> Response:
        try:
            found = bounded.cancel_pending(field, actor=_actor(who))
        except ControlsError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
        if not found:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "nothing pending for this limit")
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return router
