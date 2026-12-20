"""
trading_ai.api.explanations
===========================
Read-only routes for the phone's "Why?" screen (phase 2 W4).

    GET /api/v1/orders/{client_id}/explanation   why an order was placed
    GET /api/v1/trades/{trade_id}/explanation    why a closed trade was opened, and how it ended

Both need the ``read`` scope and answer 404 ``{"detail": "no explanation"}``
for unknown ids (or trades opened before explanations were saved).

Wiring (conductor)::

    store = ExplanationStore(history_store.engine, book=book)
    app.include_router(explanations_router(store, dependencies=read))

Response shape: :class:`ExplanationOut`. All text fields are plain English,
one line each, with no emoji or control characters.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Path, params, status
from pydantic import BaseModel, Field

from trading_ai.storage.explanations import ExplanationStore

_Id = Annotated[str, Path(min_length=1, max_length=128)]


class ReasonOut(BaseModel):
    source: str = Field(description="Which signal, e.g. 'RSI' or 'XGBoost'")
    direction: Literal["up", "down", "neutral", "close"]
    strength: float = Field(ge=0, le=1)
    text: str


class RiskOut(BaseModel):
    quantity: float
    entry_price: float | None
    stop_loss: float | None
    take_profit: float | None
    risk_reward: float | None
    adjustments: list[str]


class ExitOut(BaseModel):
    kind: Literal["stop", "target", "signal", "kill", "manual", "unknown"]
    text: str
    price: float | None
    at: str | None
    net_pnl: float | None


class ExplanationOut(BaseModel):
    explanation_id: str = Field(description="The order's client_id")
    trade_id: str | None = None
    order_id: str | None
    created_at: str | None
    format: int
    symbol: str
    side: Literal["buy", "sell"]
    action: Literal["buy", "sell", "sell_short"]
    headline: str = Field(description="One sentence: what was done and why")
    confidence: float = Field(ge=0, le=1)
    confidence_label: Literal["low", "medium", "high"]
    regime: str
    regime_text: str
    reasons: list[ReasonOut] = Field(description="Strongest first, at most 20")
    risk: RiskOut
    risk_text: list[str]
    strategy_id: str | None
    signal_at: str | None
    exit: ExitOut | None = Field(description="Only on the trade route")


def explanations_router(
    store: ExplanationStore,
    dependencies: Sequence[params.Depends] = (),
) -> APIRouter:
    router = APIRouter(dependencies=list(dependencies), tags=["explanations"])

    def _found(data: dict[str, Any] | None) -> ExplanationOut:
        if data is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no explanation")
        return ExplanationOut.model_validate(data)

    @router.get("/api/v1/orders/{client_id}/explanation", response_model=ExplanationOut)
    def order_explanation(client_id: _Id) -> ExplanationOut:
        return _found(store.get(client_id))

    @router.get("/api/v1/trades/{trade_id}/explanation", response_model=ExplanationOut)
    def trade_explanation(trade_id: _Id) -> ExplanationOut:
        return _found(store.for_trade(trade_id))

    return router
