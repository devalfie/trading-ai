"""
Append-only audit log for control actions (pause, resume, kill) and other
operator events. Shares the ``audit_log`` table with funding so there is one
place to answer "who did what, when". There is deliberately no update or
delete method.
"""

from __future__ import annotations

from typing import Any

from loguru import logger
from sqlalchemy.engine import Engine

from trading_ai.funding.store import FundingStore


class AuditLog:
    def __init__(self, engine: Engine) -> None:
        self._store = FundingStore(engine)  # creates the table if needed

    def record(self, actor: str, action: str, result: str = "ok",
               target: str | None = None, **detail: Any) -> None:
        """Never raises: an audit failure is logged loudly but can't block a kill switch."""
        try:
            self._store.audit(actor, action, result, target, **detail)
        except Exception as exc:  # noqa: BLE001
            logger.critical(f"AUDIT WRITE FAILED ({actor} {action} {result}): {exc}")

    def entries(self, limit: int = 100, action_prefix: str | None = None) -> list[dict[str, Any]]:
        return self._store.audit_entries(limit, action_prefix)
