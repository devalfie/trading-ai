"""
trading_ai.api.app
==================
FastAPI application for the phone app. Build it with create_app().

Endpoints (all under /api/v1, all need `Authorization: Bearer <token>`):

  GET  /account          balance, equity and P&L
  GET  /positions        open positions
  GET  /trades           closed trades, newest first, cursor-paginated
  GET  /status           paused / halted state
  GET  /risk             hard limits, usage, circuit breaker, recent rejections
  POST /control/pause    stop placing new orders   (control token only)
  POST /control/resume   allow orders again; clears breaker and kill (control token only)
  POST /control/kill     pause + close every position (control token, confirm="KILL")
"""

from __future__ import annotations

import base64
import binascii
import json
import secrets
from datetime import datetime, timezone
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from loguru import logger

from trading_ai.api.config import ApiSettings
from trading_ai.api.schemas import (
    AccountOut,
    BreakerOut,
    KillIn,
    PauseIn,
    RejectionOut,
    RiskOut,
    PositionOut,
    StatusOut,
    TradeOut,
    TradePage,
)
from trading_ai.api.trades import BrokerFillsTradeSource, TradeSource
from trading_ai.core.models import Trade
from trading_ai.engine.decision_engine import DecisionEngine

MAX_PAGE = 200


# ── cursor helpers ───────────────────────────────────────────
# Cursor = position of the last trade returned, as (exit_time, trade_id).
# Keyed on the trade itself rather than an offset, so trades closing
# between page loads don't cause duplicates or gaps.

def _sort_key(t: Trade) -> tuple[float, str]:
    ts = t.exit_time if t.exit_time.tzinfo else t.exit_time.replace(tzinfo=timezone.utc)
    return (ts.timestamp(), t.trade_id)


def _encode_cursor(t: Trade) -> str:
    ts, tid = _sort_key(t)
    raw = json.dumps([ts, tid]).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[float, str]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        ts, tid = json.loads(raw)
        return (float(ts), str(tid))
    except (binascii.Error, ValueError, TypeError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid cursor") from exc


# ── app factory ──────────────────────────────────────────────

def create_app(
    engine: DecisionEngine,
    settings: ApiSettings,
    trade_source: TradeSource | None = None,
) -> FastAPI:
    trades_src = trade_source or BrokerFillsTradeSource(engine.broker)

    app = FastAPI(
        title="trading-ai private API",
        docs_url=None, redoc_url=None, openapi_url=None,  # don't advertise the API
    )

    # Network allow-list: drop anything not from loopback / Tailscale
    # before auth runs, so strangers can't even probe tokens.
    @app.middleware("http")
    async def private_network_only(request: Request, call_next):  # type: ignore[no-untyped-def]
        client = request.client.host if request.client else None
        if not settings.client_allowed(client):
            logger.warning(f"API: rejected request from non-private address {client}")
            return JSONResponse({"detail": "forbidden"}, status_code=403)
        return await call_next(request)

    def _bearer(request: Request) -> str:
        header = request.headers.get("authorization", "")
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED, "missing bearer token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return token.strip()

    def require_read(request: Request) -> None:
        token = _bearer(request)
        ok = secrets.compare_digest(token, settings.token) or (
            settings.control_token is not None
            and secrets.compare_digest(token, settings.control_token)
        )
        if not ok:
            client = request.client.host if request.client else "?"
            logger.warning(f"API: bad token from {client}")
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED, "invalid token",
                headers={"WWW-Authenticate": "Bearer"},
            )

    def require_control(request: Request) -> None:
        if settings.control_token is None:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "controls are disabled on this server")
        token = _bearer(request)
        if not secrets.compare_digest(token, settings.control_token):
            client = request.client.host if request.client else "?"
            logger.warning(f"API: control attempt with wrong token from {client}")
            raise HTTPException(status.HTTP_403_FORBIDDEN, "this token cannot use controls")

    read = [Depends(require_read)]
    control = [Depends(require_control)]

    def _broker_call(fn, what: str):  # type: ignore[no-untyped-def]
        try:
            return fn()
        except Exception as exc:
            logger.error(f"API: failed to fetch {what}: {exc}")
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                                f"broker unavailable ({what})") from exc

    def _status() -> StatusOut:
        recon = engine.reconciliation_state() or {}
        return StatusOut(
            reconciliation_ok=recon.get("ok"),
            reconciliation_issues=recon.get("issues", []),
            paused=engine.is_paused,
            pause_reason=engine.pause_reason,
            paused_at=engine.paused_at,
            risk_halted=engine.risk_halted,
            mode="paper" if engine.paper_mode else "live",
            symbols=engine.symbols,
            controls_enabled=settings.control_token is not None,
            as_of=datetime.now(timezone.utc),
        )

    # Plain `def` routes: broker calls block, FastAPI runs these in a threadpool.

    @app.get("/api/v1/account", dependencies=read, response_model=AccountOut)
    def account() -> AccountOut:
        acct = _broker_call(engine.broker.get_account, "account")
        snap = _broker_call(engine.portfolio_snapshot, "portfolio")
        return AccountOut.build(acct, snap, engine.paper_mode)

    @app.get("/api/v1/positions", dependencies=read, response_model=list[PositionOut])
    def positions() -> list[PositionOut]:
        pos = _broker_call(engine.broker.get_positions, "positions")
        return [PositionOut.build(p) for p in pos]

    @app.get("/api/v1/trades", dependencies=read, response_model=TradePage)
    def trades(
        limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 50,
        cursor: str | None = None,
    ) -> TradePage:
        all_trades = sorted(_broker_call(trades_src.list_trades, "trades"),
                            key=_sort_key, reverse=True)
        if cursor:
            after = _decode_cursor(cursor)
            all_trades = [t for t in all_trades if _sort_key(t) < after]
        page = all_trades[:limit]
        more = len(all_trades) > limit
        return TradePage(
            items=[TradeOut.build(t) for t in page],
            next_cursor=_encode_cursor(page[-1]) if more and page else None,
        )

    @app.get("/api/v1/status", dependencies=read, response_model=StatusOut)
    def get_status() -> StatusOut:
        return _status()

    @app.post("/api/v1/control/pause", dependencies=control, response_model=StatusOut)
    def pause(body: PauseIn | None = None) -> StatusOut:
        reason = (body.reason if body else "paused from phone")[:200]
        engine.pause(reason)
        logger.warning(f"API: engine paused via phone ({reason})")
        return _status()

    @app.post("/api/v1/control/resume", dependencies=control, response_model=StatusOut)
    def resume() -> StatusOut:
        engine.resume()
        logger.warning("API: engine resumed via phone")
        return _status()

    @app.get("/api/v1/risk", dependencies=read, response_model=RiskOut)
    def risk() -> RiskOut:
        snap = _broker_call(engine.portfolio_snapshot, "portfolio")
        usage = engine.gate.usage()
        return RiskOut(
            limits=engine.limits.as_dict(),
            orders_last_minute=usage["orders_last_minute"],
            orders_today=usage["orders_today"],
            gross_exposure=snap.exposure,
            circuit_breaker=BreakerOut(**engine.breaker.state()),
            recent_rejections=[RejectionOut(**vars(r)) for r in engine.gate.rejections()],
            as_of=datetime.now(timezone.utc),
        )

    @app.post("/api/v1/control/kill", dependencies=control, response_model=StatusOut)
    def kill(body: KillIn) -> StatusOut:
        if body.confirm != "KILL":
            raise HTTPException(status.HTTP_400_BAD_REQUEST, 'confirm must be "KILL"')
        reason = body.reason[:200]
        logger.critical(f"API: KILL SWITCH via phone ({reason})")
        engine.kill(reason)
        return _status()

    return app
