"""
trading_ai.execution.api
========================
Read-only execution-quality routes for the phone and dashboard.

    GET /api/v1/execution/fills?limit=100&symbol=AAPL   latest TCA rows, newest first
    GET /api/v1/execution/summary?days=30               notional-weighted slippage, per symbol

Wiring (conductor)::

    app.include_router(tca_router(tca_store, dependencies=read))
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from fastapi import APIRouter, Query, params
from pydantic import BaseModel, Field

from trading_ai.execution.tca import TcaStore


class TcaFillOut(BaseModel):
    created_at: str
    parent_client_id: str
    child_client_id: str
    symbol: str
    side: str
    kind: str = Field(description="limit (worked) or market (fallback after the timeout)")
    slice_no: int
    quantity: float
    price: float
    commission: float
    arrival_mid: float
    spread_bps: float
    slippage_bps: float = Field(description="vs the arrival mid; positive = cost")
    slice_slippage_bps: float
    cost_usd: float
    latency_s: float
    quote_source: str


class TcaStatsOut(BaseModel):
    fills: int
    orders: int
    notional: float
    avg_slippage_bps: float | None
    avg_slice_slippage_bps: float | None
    avg_spread_bps: float | None
    limit_fill_share: float | None = Field(description="Share of notional filled by limit orders")
    cost_usd: float
    commission: float


class TcaSummaryOut(TcaStatsOut):
    days: int | None
    by_symbol: dict[str, TcaStatsOut]


def _fill_out(row: dict[str, Any]) -> TcaFillOut:
    data = {k: row[k] for k in TcaFillOut.model_fields if k != "created_at"}
    return TcaFillOut(created_at=row["created_at"].isoformat(), **data)


def tca_router(store: TcaStore, dependencies: Sequence[params.Depends] = ()) -> APIRouter:
    router = APIRouter(prefix="/api/v1/execution", tags=["execution"],
                       dependencies=list(dependencies))

    @router.get("/fills", response_model=list[TcaFillOut])
    def fills(limit: int = Query(100, ge=1, le=1000),
              symbol: str | None = Query(None, min_length=1, max_length=32)) -> list[TcaFillOut]:
        return [_fill_out(r) for r in store.recent(limit=limit, symbol=symbol)]

    @router.get("/summary", response_model=TcaSummaryOut)
    def summary(days: int = Query(30, ge=1, le=3660)) -> TcaSummaryOut:
        return TcaSummaryOut(**store.summary(days=days))

    return router
