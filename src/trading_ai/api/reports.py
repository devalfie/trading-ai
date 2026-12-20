"""
trading_ai.api.reports
======================
Statements and exports for the phone (read scope). Built on
``trading_ai.reporting``; mounted by ``create_app`` when a database is present.

  GET /api/v1/statements                      months with activity, newest first
  GET /api/v1/statements/{yyyy-mm}?format=    statement as csv (default) or html
  GET /api/v1/exports/realised?tax_year=&rules=uk|fifo&format=csv|html
  GET /api/v1/exports/{kind}                  raw table export as CSV (streamed)
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from datetime import date
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, params, status
from fastapi.responses import HTMLResponse, PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel
from sqlalchemy.engine import Engine

FX_FILE_ENV = "TRADING_REPORTING_FX_FILE"
TZ_ENV = "TRADING_REPORTING_TZ"


class StatementMonthOut(BaseModel):
    month: str          # yyyy-mm, use in /statements/{month}
    label: str
    first_day: date
    last_day: date


def _text(body: str, fmt: str, filename: str) -> Response:
    if fmt == "html":
        return HTMLResponse(body)
    return PlainTextResponse(body, media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def reports_router(engine: Engine, book: str, *,
                   dependencies: Sequence[params.Depends] = ()) -> APIRouter:
    from trading_ai.reporting import exports, periods, render
    from trading_ai.reporting.statements import available_months, build_statement

    router = APIRouter(prefix="/api/v1", dependencies=list(dependencies), tags=["reports"])
    tz = os.environ.get(TZ_ENV, "UTC")

    @router.get("/statements", response_model=list[StatementMonthOut])
    def statements() -> list[StatementMonthOut]:
        return [StatementMonthOut(month=p.first_day.strftime("%Y-%m"), label=p.label,
                                  first_day=p.first_day, last_day=p.last_day)
                for p in available_months(engine, book, tz)]

    @router.get("/statements/{month}")
    def statement(month: str, format: Literal["csv", "html"] = "csv") -> Response:  # noqa: A002
        try:
            period = periods.month(month, tz)
        except ValueError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such month") from exc
        st = build_statement(engine, book, period)
        body = render.statement_csv(st) if format == "csv" else render.statement_html(st)
        return _text(body, format, f"statement-{month}.csv")

    @router.get("/exports/realised")
    def realised(tax_year: str | None = Query(None, description="UK '2026-27' or a calendar "
                                              "year '2026' (default: the current one)"),
                 rules: Literal["uk", "fifo"] = "uk",
                 format: Literal["csv", "html"] = "csv") -> Response:  # noqa: A002
        from trading_ai.reporting.fx import FxError, IdentityRates, TableRates
        from trading_ai.reporting.lots import fifo_gains, uk_gains
        from trading_ai.reporting.sources import tax_fills
        if tax_year is None:
            today = date.today()
            tax_year = (periods.uk_tax_year_of(today).label if rules == "uk"
                        else str(today.year))
        try:
            period = (periods.uk_tax_year(tax_year) if rules == "uk"
                      else periods.calendar_year(int(tax_year)))
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"bad tax_year: {exc}") from exc
        fills = tax_fills(engine, book=book)
        try:
            if rules == "uk":
                fx_file = os.environ.get(FX_FILE_ENV)
                fx: Any = TableRates.from_csv(fx_file) if fx_file else IdentityRates()
                rep = uk_gains(fills, period.first_day, period.last_day, fx=fx)
            else:
                rep = fifo_gains(fills, period.first_day, period.last_day)
        except (FxError, OSError) as exc:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                                f"exchange rates unavailable: {exc}") from exc
        body = render.gains_csv(rep) if format == "csv" else render.gains_html(rep)
        return _text(body, format, f"gains-{tax_year}-{rules}.csv")

    @router.get("/exports/{kind}")
    def export(kind: str) -> Response:
        if kind not in exports.KINDS:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such export")
        try:
            chunks = exports.iter_export(engine, kind, fmt="csv", book=book)
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
        return StreamingResponse(chunks, media_type="text/csv",
                                 headers={"Content-Disposition":
                                          f'attachment; filename="{kind}.csv"'})

    return router
