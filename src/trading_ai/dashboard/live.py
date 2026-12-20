"""
trading_ai.dashboard.live
=========================
Optional live state for the dashboard: things only the running engine knows
(pause, circuit breaker, recent rejections, activity feed, positions with the
stop/target the engine is enforcing right now).

Two sources return the same plain-dict shapes:

* ``EngineLive``  — in-process, when started with ``trading-ai run --with-dashboard``
* ``ApiLive``     — over HTTP from the private phone API using the **read** token,
                    for a standalone ``trading-ai dashboard`` next to a running engine

Both are read-only. The dashboard never pauses, kills or moves money.
"""

from __future__ import annotations

import os
import threading
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx

API_URL_ENV = "TRADING_DASHBOARD_API_URL"
API_TOKEN_ENV = "TRADING_API_TOKEN"
DEFAULT_API_PORT = 8765


class LiveSource(Protocol):
    def available(self) -> bool: ...
    def describe(self) -> str: ...
    def last_error(self) -> str | None: ...
    def status(self) -> dict[str, Any]: ...
    def risk(self) -> dict[str, Any]: ...
    def activity(self, limit: int) -> list[dict[str, Any]]: ...
    def positions(self) -> list[dict[str, Any]]: ...


def _iso(ts: Any) -> datetime | None:
    if ts is None or isinstance(ts, datetime):
        return ts
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


# ── in-process engine ────────────────────────────────────────

class EngineLive:
    """Reads a ``DecisionEngine`` (and its broker) living in this process."""

    def __init__(self, engine: Any, broker: Any | None = None) -> None:
        self.engine = engine
        self.broker = broker if broker is not None else getattr(engine, "broker", None)
        self._error: str | None = None

    def available(self) -> bool:
        return True

    def describe(self) -> str:
        return "live engine"

    def last_error(self) -> str | None:
        return self._error

    def status(self) -> dict[str, Any]:
        e = self.engine
        recon = e.reconciliation_state() or {}
        return {
            "paused": bool(e.is_paused), "pause_reason": e.pause_reason,
            "risk_halted": bool(e.risk_halted),
            "mode": "paper" if e.paper_mode else "live",
            "symbols": list(e.symbols),
            "reconciliation_ok": recon.get("ok"),
            "reconciliation_issues": list(recon.get("issues", [])),
        }

    def risk(self) -> dict[str, Any]:
        e = self.engine
        usage = e.gate.usage()
        snap = e.portfolio_snapshot()
        return {
            "limits": e.limits.as_dict(),
            "orders_last_minute": usage["orders_last_minute"],
            "orders_today": usage["orders_today"],
            "gross_exposure": snap.exposure,
            "circuit_breaker": dict(e.breaker.state()),
            "recent_rejections": [dict(vars(r)) for r in e.gate.rejections()],
        }

    def activity(self, limit: int) -> list[dict[str, Any]]:
        return [{"id": a.id, "at": a.at, "kind": a.kind, "level": a.level,
                 "message": a.message, "symbol": a.symbol}
                for a in self.engine.activity.recent(limit)]

    def positions(self) -> list[dict[str, Any]]:
        if self.broker is None:
            raise RuntimeError("no broker")
        out = []
        for p in self.broker.get_positions():
            lv = self.engine.exits.levels(p.symbol)
            out.append({
                "symbol": p.symbol, "side": p.side.value, "quantity": p.quantity,
                "avg_entry_price": p.avg_entry_price, "last_price": p.last_price,
                "market_value": p.market_value, "unrealised_pnl": p.unrealised_pnl,
                "unrealised_pnl_pct": p.unrealised_pnl_pct,
                "stop_loss": lv.effective_stop() if lv else p.stop_loss,
                "take_profit": lv.take_profit if lv else p.take_profit,
            })
        return out


# ── phone API over HTTP (read token) ─────────────────────────

class ApiTokenRejected(RuntimeError):
    pass


class ApiLive:
    """
    Reads the private phone API with the read token.

    After a 401/403 it stops calling the API until restart: retrying a bad
    token would trip the API's failed-auth lockout and could block the phone.
    """

    def __init__(self, base_url: str, token: str, timeout: float = 3.0,
                 client: httpx.Client | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self._client = client or httpx.Client(base_url=self.base_url, timeout=timeout)
        self._client.headers["Authorization"] = f"Bearer {token}"
        self._lock = threading.Lock()
        self._error: str | None = None
        self._rejected = False

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> ApiLive | None:
        """``ApiLive`` if a read token is configured, else None."""
        env = dict(os.environ) if env is None else env
        token = (env.get(API_TOKEN_ENV) or "").strip()
        if not token:
            return None
        url = (env.get(API_URL_ENV) or "").strip()
        if not url:
            port = (env.get("TRADING_API_PORT") or "").strip() or str(DEFAULT_API_PORT)
            url = f"http://127.0.0.1:{port}"
        return cls(url, token)

    def available(self) -> bool:
        return not self._rejected and self._error is None

    def describe(self) -> str:
        return f"phone API {self.base_url}"

    def last_error(self) -> str | None:
        return self._error

    def _get(self, path: str, **params: Any) -> Any:
        if self._rejected:
            raise ApiTokenRejected("API rejected the read token; restart the dashboard to retry")
        try:
            resp = self._client.get(path, params=params or None)
        except httpx.HTTPError as exc:
            with self._lock:
                self._error = f"unreachable ({type(exc).__name__})"
            raise
        if resp.status_code in (401, 403):
            with self._lock:
                self._rejected = True
                self._error = "read token rejected (check TRADING_API_TOKEN)"
            raise ApiTokenRejected(self._error)
        resp.raise_for_status()
        with self._lock:
            self._error = None
        return resp.json()

    def status(self) -> dict[str, Any]:
        d = self._get("/api/v1/status")
        return {k: d.get(k) for k in ("paused", "pause_reason", "risk_halted", "mode",
                                      "symbols", "reconciliation_ok", "reconciliation_issues")}

    def risk(self) -> dict[str, Any]:
        d = self._get("/api/v1/risk")
        breaker = dict(d.get("circuit_breaker") or {})
        if "tripped_at" in breaker:
            breaker["tripped_at"] = _iso(breaker["tripped_at"])
        return {
            "limits": d.get("limits", {}),
            "orders_last_minute": d.get("orders_last_minute"),
            "orders_today": d.get("orders_today"),
            "gross_exposure": d.get("gross_exposure"),
            "circuit_breaker": breaker,
            "recent_rejections": [{**r, "at": _iso(r.get("at"))}
                                  for r in d.get("recent_rejections", [])],
        }

    def activity(self, limit: int) -> list[dict[str, Any]]:
        return [{**a, "at": _iso(a.get("at"))}
                for a in self._get("/api/v1/activity", limit=min(limit, 200))]

    def positions(self) -> list[dict[str, Any]]:
        keys = ("symbol", "side", "quantity", "avg_entry_price", "last_price", "market_value",
                "unrealised_pnl", "unrealised_pnl_pct", "stop_loss", "take_profit")
        return [{k: p.get(k) for k in keys} for p in self._get("/api/v1/positions")]
