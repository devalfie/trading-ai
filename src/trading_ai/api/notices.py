"""
trading_ai.api.notices
======================
GET /api/v1/notices (read scope): what the owner should know about the engine
right now, in plain words, for the phone's home screen. Reads only.

* a share with no prices, or prices coming from the backup source (from the
  activity feed);
* a paper or live account drifting from the tested engine (from the audit log);
* whether real money is locked, and why (``governance/proof.py``).

The proof replays the whole forward record, so an answer is kept for a few
minutes.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, params
from loguru import logger
from sqlalchemy.engine import Engine

from trading_ai.api.schemas import NoticeOut, NoticesOut, RealMoneyOut

CACHE_SECONDS = 300.0
RECENT = timedelta(hours=72)        # long enough to still show Friday's problem on Monday
DRIFT_RECENT = timedelta(days=7)
ACTIVITY_LOOKBACK = 500


def _listed(symbols: list[str]) -> str:
    shown = ", ".join(sorted(symbols)[:6])
    return shown + (f" and {len(symbols) - 6} more" if len(symbols) > 6 else "")


def data_notices(activity: Any, now: datetime) -> list[NoticeOut]:
    """Missing prices and the backup price source, from the newest entry for each share."""
    backup: dict[str, str] = {}
    missing: dict[str, datetime] = {}                    # newest time each had none
    for item in activity.recent(ACTIVITY_LOOKBACK):     # newest first
        if item.symbol is None or now - item.at > RECENT:
            continue
        if item.kind == "backup_data":
            backup.setdefault(item.symbol, item.level)
        elif item.kind == "stale_data":
            missing.setdefault(item.symbol, item.at)
    out = []
    if missing:
        out.append(NoticeOut(
            key="missing_prices", level="warning",
            title=f"Prices were missing for {_listed(list(missing))}",
            detail=f"Last seen missing on {max(missing.values()):%a %d %b}. The engine skipped "
                   "rather than trade on old prices. It may be over by now: see Activity."))
    on_backup = [s for s, level in backup.items() if level != "info"]   # info = main is back
    if on_backup:
        out.append(NoticeOut(
            key="backup_prices", level="warning",
            title=f"Price source trouble: {_listed(on_backup)}",
            detail="The main source failed. The engine uses the backup (Alpaca) only where it "
                   "agrees with recent prices, and otherwise does not trade. See Activity."))
    return out


def drift_notices(db: Engine, now: datetime) -> list[NoticeOut]:
    from trading_ai.funding.store import FundingStore
    from trading_ai.governance.drift import ALERT_ACTION

    for entry in FundingStore(db).audit_entries(50, ALERT_ACTION):
        if now - entry["at"] <= DRIFT_RECENT:
            problems = "; ".join(entry["detail"].get("problems", [])[:3])
            return [NoticeOut(
                key="drift", level="warning", title="Trading has drifted from the tested engine",
                detail=f"{problems or 'The account did not do what the test did'}. Price "
                       "differences do not explain it.")]
    return []


def real_money(db: Engine) -> RealMoneyOut:
    from trading_ai.governance.proof import assess

    verdict = assess(db)
    return RealMoneyOut(locked=not verdict.passed, reasons=verdict.reasons)


def notices_router(activity: Any, db: Engine | None, *,
                   dependencies: Sequence[params.Depends] = (),
                   clock: Callable[[], float] = time.monotonic) -> APIRouter:
    router = APIRouter(prefix="/api/v1", dependencies=list(dependencies), tags=["notices"])
    lock = threading.Lock()
    cached: list[tuple[float, RealMoneyOut | None]] = []

    def _real_money() -> RealMoneyOut | None:
        if db is None:
            return None
        with lock:
            if cached and clock() - cached[0][0] < CACHE_SECONDS:
                return cached[0][1]
            try:
                answer: RealMoneyOut | None = real_money(db)
            except Exception as exc:  # noqa: BLE001 - the other notices must still show
                logger.error(f"API: could not check the real-money proof: {exc}")
                answer = None
            cached[:] = [(clock(), answer)]
            return answer

    @router.get("/notices", response_model=NoticesOut)
    def notices() -> NoticesOut:
        now = datetime.now(UTC)
        found = data_notices(activity, now)
        if db is not None:
            try:
                found += drift_notices(db, now)
            except Exception as exc:  # noqa: BLE001
                logger.error(f"API: could not read drift alerts: {exc}")
                found.append(NoticeOut(
                    key="unchecked", level="warning", title="Could not check for drift",
                    detail="The server could not read its records. See its log."))
        return NoticesOut(notices=found, real_money=_real_money(), as_of=now)

    return router
