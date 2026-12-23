"""
trading_ai.api.forward
======================
GET /api/v1/forward (read scope): is the engine beating cash or a share fund, in
pounds? Built from the forward record; mounted by ``create_app`` when a database
is present.

The record changes once a day and scoring it resamples it thousands of times, so
an answer is kept for a few minutes.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, params, status
from loguru import logger
from sqlalchemy.engine import Engine

from trading_ai.api.schemas import ForwardOut
from trading_ai.research.forward.scorecard import MIN_DAYS, PROOF_DAYS, scorecard

CACHE_SECONDS = 300.0


def forward_router(engine: Engine, *, dependencies: Sequence[params.Depends] = (),
                   clock: Callable[[], float] = time.monotonic) -> APIRouter:
    router = APIRouter(prefix="/api/v1", dependencies=list(dependencies), tags=["forward"])
    lock = threading.Lock()
    cached: list[tuple[float, ForwardOut]] = []

    @router.get("/forward", response_model=ForwardOut)
    def forward() -> ForwardOut:
        with lock:      # one scoring at a time; the phone asks again and again
            if cached and clock() - cached[0][0] < CACHE_SECONDS:
                return cached[0][1]
            try:
                card = scorecard(engine)
            except Exception as exc:
                logger.error(f"API: could not score the forward record: {exc}")
                raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                                    "the forward record could not be read") from exc
            fields = asdict(card)
            fields["comparisons"] = list(fields["comparisons"].values())
            out = ForwardOut.model_validate({**fields, "min_days": MIN_DAYS,
                                             "proof_days": PROOF_DAYS,
                                             "as_of": datetime.now(UTC)})
            cached[:] = [(clock(), out)]
            return out

    return router
