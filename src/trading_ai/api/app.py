"""
trading_ai.api.app
==================
FastAPI application for the phone app. Build it with create_app().

Unauthenticated (still private-network only): GET /healthz, GET /readyz.

Endpoints (all under /api/v1, all need `Authorization: Bearer <token>`):

  GET  /account          balance, equity and P&L
  GET  /positions        open positions
  GET  /trades           closed trades, newest first, cursor-paginated
  GET  /status           paused / halted state
  GET  /risk             hard limits, usage, circuit breaker, recent rejections
  GET  /notices          what needs the owner's attention, in plain words
  GET  /forward          engine against cash and a share fund, in pounds       [needs database]
  GET  /equity           equity curve (?range=1d|1w|1m|3m|1y|all)        [needs database]
  GET  /pnl/daily        P&L per day (?days=30)                          [needs database]
  GET  /performance      win rate, profit factor, Sharpe, drawdown, exposure
  GET  /activity         engine activity feed, newest first (?after_id= for polling)
  POST /control/pause    stop placing new orders   (control token only)
  POST /control/resume   allow orders again; clears breaker and kill (control token only)
  GET  /funding          balances, limits, saved bank accounts            [read]
  GET  /funding/transfers recent deposits and withdrawals                 [read]
  POST /funding/transfers request a transfer → challenge               (funding token)
  POST /funding/transfers/{id}/confirm  challenge + amount typed again (funding token)
  POST /funding/transfers/{id}/cancel                                  (funding token)
  POST /control/kill     pause + close every position (control token, confirm="KILL")
"""

from __future__ import annotations

import base64
import binascii
import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from loguru import logger

from trading_ai.analytics import performance as perf
from trading_ai.api.config import ApiSettings
from trading_ai.api.devices import Authorizer, DeviceRegistry, devices_router
from trading_ai.api.history import HistorySource
from trading_ai.api.safety_view import OVERNIGHT_GAP, SafetyView, overnight_gap_loss
from trading_ai.api.schemas import (
    AccountOut,
    ActivityOut,
    BankAccountOut,
    BreakerOut,
    DailyPnlOut,
    EquityOut,
    EquityPoint,
    ExposureOut,
    FundingSummaryOut,
    KillIn,
    PauseIn,
    PerformanceOut,
    PositionOut,
    RejectionOut,
    RiskOut,
    StatusOut,
    TradeOut,
    TradePage,
    TransferConfirmIn,
    TransferCreatedOut,
    TransferOut,
    TransferRequestIn,
)
from trading_ai.api.trades import BrokerFillsTradeSource, TradeSource
from trading_ai.core.models import Trade
from trading_ai.data.fx import PoundRate
from trading_ai.engine.decision_engine import DecisionEngine
from trading_ai.funding.models import FundingError
from trading_ai.risk import policy

if TYPE_CHECKING:
    from trading_ai.funding.service import FundingService
    from trading_ai.storage.audit import AuditLog

MAX_PAGE = 200


# ── cursor helpers ───────────────────────────────────────────
# Cursor = position of the last trade returned, as (exit_time, trade_id).
# Keyed on the trade itself rather than an offset, so trades closing
# between page loads don't cause duplicates or gaps.

def _sort_key(t: Trade) -> tuple[float, str]:
    ts = t.exit_time if t.exit_time.tzinfo else t.exit_time.replace(tzinfo=UTC)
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
    history: HistorySource | None = None,
    funding: FundingService | None = None,
    audit: AuditLog | None = None,
    devices: DeviceRegistry | None = None,
    notifier: Any | None = None,
    explanations: Any | None = None,
    reports: tuple[Any, str] | None = None,
    push: tuple[Any, Any] | None = None,
    controls: Any | None = None,
    accounts: Any | None = None,
    governance: tuple[Any, Any, str] | None = None,
    tca: Any | None = None,
    pounds: PoundRate | None = None,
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

    # Who may call what: paired devices (scoped, revocable; `trading-ai pair`)
    # first, then the legacy shared env tokens.
    authz = Authorizer.from_settings(settings, devices)
    require_read = authz.require_scope("read")
    require_control = authz.require_scope(
        "control", available=lambda: authz.scope_enabled("control"),
        unavailable_detail="controls are disabled on this server")
    require_funding = authz.require_scope(
        "funding", available=lambda: funding is not None and authz.scope_enabled("funding"),
        unavailable_detail="deposits and withdrawals are disabled on this server")
    if devices is not None:
        app.include_router(devices_router(devices, authz, notifier=notifier, audit=audit))
        if push is not None:   # (PushStore, WebPushNotifier | None)
            from trading_ai.notify.webpush import push_router
            app.include_router(push_router(push[0], authz, sender=push[1]))

    @app.exception_handler(FundingError)
    async def funding_error(request: Request, exc: FundingError) -> JSONResponse:
        return JSONResponse({"detail": exc.message, "code": exc.code},
                            status_code=exc.http_status)

    def _audit(request: Request, action: str, result: str = "ok", **detail: Any) -> None:
        if audit is not None:
            client = request.client.host if request.client else None
            audit.record("phone-control", action, result, client=client, **detail)

    read = [Depends(require_read)]
    money = [Depends(require_funding)]
    control = [Depends(require_control)]

    if explanations is not None:
        from trading_ai.api.explanations import explanations_router
        app.include_router(explanations_router(explanations, dependencies=read))

    if controls is not None:  # BoundedLimits (needs a database)
        from trading_ai.controls.router import controls_router
        app.include_router(controls_router(controls, authz))

    if tca is not None:  # TcaStore (smart execution on, with a database)
        from trading_ai.execution.api import tca_router
        app.include_router(tca_router(tca, dependencies=read))

    if governance is not None:  # (GovernanceService, sqlalchemy engine, book)
        from trading_ai.governance import attribute_book
        from trading_ai.governance.router import governance_router
        gov, gov_db, gov_book = governance
        app.include_router(governance_router(
            gov, authz, attribution=lambda: attribute_book(gov_db, gov_book)))

    if accounts is not None:  # AccountsApi (needs a database): GET /accounts, ?book=
        from trading_ai.api.accounts import accounts_router
        app.include_router(accounts_router(accounts, dependencies=read))

    def _own(book: str | None) -> bool:
        """No ?book=, or ?book= naming this engine's own book: live broker data applies."""
        return accounts is None or not book or accounts.is_own(book)

    def _accounts() -> Any:
        if accounts is None:   # _own() is True without accounts, so never reached
            raise HTTPException(status.HTTP_404_NOT_FOUND, "accounts view is not set up")
        return accounts

    if reports is not None:   # (sqlalchemy engine, book)
        from trading_ai.api.reports import reports_router
        app.include_router(reports_router(reports[0], reports[1], dependencies=read))
        from trading_ai.api.forward import forward_router
        app.include_router(forward_router(reports[0], dependencies=read))
        from trading_ai.api.notices import notices_router
        app.include_router(notices_router(engine.activity, reports[0], dependencies=read))

    def _why(signal_ids: list[str | None]) -> dict[str, str]:
        if explanations is None:
            return {}
        try:
            return dict(explanations.ids_for_signals(signal_ids))
        except Exception as exc:  # explanations are optional; never break a list
            logger.warning(f"API: explanation lookup failed: {exc}")
            return {}

    def _broker_call(fn, what: str):  # type: ignore[no-untyped-def]
        try:
            return fn()
        except Exception as exc:
            logger.error(f"API: failed to fetch {what}: {exc}")
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                                f"broker unavailable ({what})") from exc

    safety = SafetyView(engine)

    def _status() -> StatusOut:
        recon = engine.reconciliation_state() or {}
        drawdown = safety.drawdown_from_high()
        return StatusOut(
            reconciliation_ok=recon.get("ok"),
            reconciliation_issues=recon.get("issues", []),
            paused=engine.is_paused,
            pause_reason=engine.pause_reason,
            paused_at=engine.paused_at,
            risk_halted=engine.risk_halted,
            mode="paper" if engine.paper_mode else "live",
            symbols=engine.symbols,
            controls_enabled=authz.scope_enabled("control"),
            as_of=datetime.now(UTC),
            drawdown_from_high=drawdown,
            drawdown_floor=policy.MAX_DRAWDOWN_FROM_HIGH,
            floor_blocked=safety.floor_blocks(drawdown),
        )

    # Plain `def` routes: broker calls block, FastAPI runs these in a threadpool.

    @app.get("/api/v1/account", dependencies=read, response_model=AccountOut)
    def account() -> AccountOut:
        acct = _broker_call(engine.broker.get_account, "account")
        snap = _broker_call(engine.portfolio_snapshot, "portfolio")
        return AccountOut.build(acct, snap, engine.paper_mode,
                                pounds.current() if pounds else None)

    @app.get("/api/v1/positions", dependencies=read, response_model=list[PositionOut])
    def positions(book: str | None = None) -> list[PositionOut]:
        if not _own(book):   # another account: positions from its last engine sync
            stored = [PositionOut.from_row(r)
                      for r in _db(lambda: _accounts().positions(book), "positions")]
            return _mark_sleeve(stored, book)
        pos = _broker_call(engine.broker.get_positions, "positions")
        out = []
        stops = safety.broker_stop_symbols() if pos else set()
        lasting = safety.lasting_stop_quantities() if pos else {}
        for p in pos:
            item = PositionOut.build(p)
            item.broker_stop = p.symbol in stops
            item.lasting_stop_quantity = lasting.get(p.symbol, 0.0)
            lv = engine.exits.levels(p.symbol)
            if lv is not None:  # levels the engine actually enforces
                item.stop_loss = lv.effective_stop()
                item.take_profit = lv.take_profit
            out.append(item)
        return _mark_sleeve(out, book)

    def _mark_sleeve(items: list[PositionOut], book: str | None) -> list[PositionOut]:
        src = accounts.history(book) if accounts is not None and book else history
        if not items or src is None:
            return items
        try:
            funds = src.sleeve_symbols()
        except Exception as exc:  # a label only; never lose the positions over it
            logger.warning(f"API: fund mix lookup failed: {exc}")
            return items
        for item in items:
            item.sleeve = item.symbol in funds
        return items

    @app.get("/api/v1/trades", dependencies=read, response_model=TradePage)
    def trades(
        limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 50,
        cursor: str | None = None,
        book: str | None = None,
    ) -> TradePage:
        src = trades_src if _own(book) else _accounts().trade_source(book)
        all_trades = sorted(_broker_call(src.list_trades, "trades"),
                            key=_sort_key, reverse=True)
        if cursor:
            after = _decode_cursor(cursor)
            all_trades = [t for t in all_trades if _sort_key(t) < after]
        page = all_trades[:limit]
        more = len(all_trades) > limit
        why = _why([t.signal_id for t in page])
        return TradePage(
            items=[TradeOut.build(t, why.get(t.signal_id) if t.signal_id else None)
                   for t in page],
            next_cursor=_encode_cursor(page[-1]) if more and page else None,
        )

    @app.get("/api/v1/status", dependencies=read, response_model=StatusOut)
    def get_status() -> StatusOut:
        return _status()

    @app.post("/api/v1/control/pause", dependencies=control, response_model=StatusOut)
    def pause(request: Request, body: PauseIn | None = None) -> StatusOut:
        reason = (body.reason if body else "paused from phone")[:200]
        engine.pause(reason)
        _audit(request, "control.pause", reason=reason)
        logger.warning(f"API: engine paused via phone ({reason})")
        return _status()

    @app.post("/api/v1/control/resume", dependencies=control, response_model=StatusOut)
    def resume(request: Request) -> StatusOut:
        note = engine.resume()   # e.g. "drawdown stop re-based at $X on resume (old peak $Y)"
        _audit(request, "control.resume", **({"note": note} if note else {}))
        logger.warning("API: engine resumed via phone")
        return _status()

    @app.get("/api/v1/risk", dependencies=read, response_model=RiskOut)
    def risk() -> RiskOut:
        snap = _broker_call(engine.portfolio_snapshot, "portfolio")
        usage = engine.gate.usage()
        gap = overnight_gap_loss(snap.positions)
        return RiskOut(
            overnight_gap_drop=OVERNIGHT_GAP,
            overnight_gap_loss=gap,
            overnight_gap_loss_pct=gap / snap.equity if snap.equity > 0 else 0.0,
            limits=engine.limits.as_dict(),
            orders_last_minute=usage["orders_last_minute"],
            orders_today=usage["orders_today"],
            gross_exposure=snap.exposure,
            circuit_breaker=BreakerOut(**engine.breaker.state()),
            recent_rejections=[RejectionOut(**vars(r)) for r in engine.gate.rejections()],
            as_of=datetime.now(UTC),
        )

    @app.post("/api/v1/control/kill", dependencies=control, response_model=StatusOut)
    def kill(request: Request, body: KillIn) -> StatusOut:
        if body.confirm != "KILL":
            _audit(request, "control.kill", "refused", code="bad_confirm")
            raise HTTPException(status.HTTP_400_BAD_REQUEST, 'confirm must be "KILL"')
        reason = body.reason[:200]
        _audit(request, "control.kill", reason=reason)
        logger.critical(f"API: KILL SWITCH via phone ({reason})")
        engine.kill(reason)
        return _status()

    # ── health (no token; network allow-list still applies) ──

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> JSONResponse:
        # Fails when the trading loop stops ticking, so Docker/systemd restart it.
        if not engine.is_alive():
            return JSONResponse({"status": "engine loop stalled"}, status_code=503)
        # While it still watches the stops a restart would lose that, so "loop" tells
        # the Windows supervisor to leave it running. Without it, a restart is due.
        if getattr(engine, "database_problem", None):
            body = {"status": "database unusable"}
            if getattr(engine, "stops_watched", False):
                body["loop"] = "running"
            return JSONResponse(body, status_code=503)
        return JSONResponse({"status": "ok"})

    @app.get("/readyz", include_in_schema=False)
    def readyz() -> JSONResponse:
        try:
            ok = bool(engine.broker.is_connected())
        except Exception:
            ok = False
        return JSONResponse({"status": "ready" if ok else "broker unavailable"},
                            status_code=200 if ok else 503)

    # ── analytics ────────────────────────────────────────────

    def _history(book: str | None = None) -> HistorySource:
        if accounts is not None and book:
            return accounts.history(book)  # type: ignore[no-any-return]
        if history is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND,
                                "history is disabled (engine started with --no-db)")
        return history

    def _range(key: str) -> datetime | None:
        try:
            return perf.range_start(key)
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    def _db(fn, what: str):  # type: ignore[no-untyped-def]
        try:
            return fn()
        except HTTPException:
            raise
        except Exception as exc:
            logger.error(f"API: database read failed ({what}): {exc}")
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                                f"database unavailable ({what})") from exc

    @app.get("/api/v1/equity", dependencies=read, response_model=EquityOut)
    def equity(range: str = "1m",  # noqa: A002 — public query name
               points: Annotated[int, Query(ge=10, le=2000)] = 500,
               book: str | None = None) -> EquityOut:
        h, since = _history(book), _range(range)
        rows = _db(lambda: h.balances(since), "equity")
        curve = perf.equity_curve(rows, max_points=points)
        return EquityOut(range=range, points=[EquityPoint(**p) for p in curve],
                         as_of=datetime.now(UTC))

    @app.get("/api/v1/pnl/daily", dependencies=read, response_model=list[DailyPnlOut])
    def pnl_daily(days: Annotated[int, Query(ge=1, le=366)] = 30,
                  book: str | None = None) -> list[DailyPnlOut]:
        h = _history(book)
        # one extra day so the first returned day has a previous close
        since = datetime.now(UTC) - timedelta(days=days + 1)
        rows = _db(lambda: h.balances(since), "balances")
        trades = _db(lambda: h.trades(since), "trades")
        flows = _db(lambda: h.flows(since), "flows")
        interest = _db(lambda: h.interest(since), "income")
        out = perf.daily_pnl(rows, trades, flows, interest)[-days:]
        return [DailyPnlOut(**d) for d in out][::-1]

    @app.get("/api/v1/performance", dependencies=read, response_model=PerformanceOut)
    def performance(range: str = "all",  # noqa: A002
                    book: str | None = None) -> PerformanceOut:
        h, since = _history(book), _range(range)
        rows = _db(lambda: h.balances(since), "balances")
        trades = _db(lambda: h.trades(since), "trades")
        flows = _db(lambda: h.flows(since), "flows")
        interest = _db(lambda: h.interest(since), "income")
        sleeve = _db(h.sleeve_symbols, "fills")
        summary = perf.performance_summary(rows, trades, flows, interest, sleeve)
        if _own(book):
            acct = _broker_call(engine.broker.get_account, "account")
            pos = _broker_call(engine.broker.get_positions, "positions")
            exposure = [ExposureOut(**e) for e in perf.exposure_by_symbol(pos, acct.equity)]
        else:   # stored positions and the latest equity of the chosen book(s)
            stored = _db(lambda: _accounts().positions(book), "positions")
            eq = float(rows[-1]["equity"]) if rows else 0.0
            exposure = [ExposureOut(**e) for e in perf.exposure_by_symbol(
                [PositionOut.from_row(r) for r in stored], eq)]
        return PerformanceOut(range=range, exposure=exposure,
                              as_of=datetime.now(UTC), **summary)

    @app.get("/api/v1/activity", dependencies=read, response_model=list[ActivityOut])
    def activity(limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 50,
                 after_id: int | None = None) -> list[ActivityOut]:
        items = engine.activity.recent(limit, after_id)
        why = _why([a.data.get("signal_id") for a in items if a.kind == "order"])
        return [ActivityOut(id=a.id, at=a.at, kind=a.kind, level=a.level,
                            message=a.message, symbol=a.symbol,
                            explanation_id=why.get(a.data.get("signal_id") or "")
                            if a.kind == "order" else None)
                for a in items]

    # ── funding ──────────────────────────────────────────────

    def _funding() -> FundingService:
        if funding is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "funding is not set up on this server")
        return funding

    @app.get("/api/v1/funding", dependencies=read, response_model=FundingSummaryOut)
    def funding_summary() -> FundingSummaryOut:
        f = _funding()
        summary = _db(f.summary, "funding")
        accounts = [BankAccountOut(account_id=a.account_id, label=a.label, last4=a.last4,
                                   withdrawals_allowed_from=a.withdrawals_allowed_from)
                    for a in _db(f.store.list_bank_accounts, "bank accounts")]
        return FundingSummaryOut(transfers_enabled=settings.funding_token is not None,
                                 accounts=accounts, as_of=datetime.now(UTC), **summary)

    @app.get("/api/v1/funding/transfers", dependencies=read, response_model=list[TransferOut])
    def list_transfers(limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 50) -> list[TransferOut]:
        f = _funding()
        _db(f.expire_stale, "funding")
        return [TransferOut.build(t) for t in _db(lambda: f.store.list_transfers(limit), "transfers")]

    @app.post("/api/v1/funding/transfers", dependencies=money, status_code=201,
              response_model=TransferCreatedOut)
    def request_transfer(body: TransferRequestIn) -> TransferCreatedOut:
        t, challenge = _funding().request(body.direction, body.amount, body.bank_account_id,
                                          body.idempotency_key, actor="phone-funding")
        if not challenge:  # idempotent replay of a transfer that already moved on
            raise HTTPException(status.HTTP_409_CONFLICT,
                                f"transfer {t.transfer_id} is already {t.status.value}")
        return TransferCreatedOut(transfer=TransferOut.build(t), challenge=challenge)

    @app.post("/api/v1/funding/transfers/{transfer_id}/confirm", dependencies=money,
              response_model=TransferOut)
    def confirm_transfer(transfer_id: str, body: TransferConfirmIn) -> TransferOut:
        t = _funding().confirm(transfer_id, body.challenge, body.amount, actor="phone-funding")
        return TransferOut.build(t)

    @app.post("/api/v1/funding/transfers/{transfer_id}/cancel", dependencies=money,
              response_model=TransferOut)
    def cancel_transfer(transfer_id: str) -> TransferOut:
        return TransferOut.build(_funding().cancel(transfer_id, actor="phone-funding"))

    return app
