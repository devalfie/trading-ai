"""
trading_ai.dashboard.data
=========================
Everything the dashboard shows, as plain dicts and lists, read from the same
sources as the phone API:

* the trade-history database (``TradingStore``): balances, trades, orders,
  positions, saved stop/target levels
* the funding ledger and audit log (read-only: the dashboard never moves money)
* optionally a *live* source for state that only the running engine knows
  (pause, circuit breaker, risk rejections, activity feed)

The UI layer (``dashboard.app``) only formats what this module returns, so all
the logic here is testable without a browser.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from loguru import logger
from sqlalchemy import desc, inspect, select

from trading_ai.analytics import performance as perf
from trading_ai.analytics.performance import Flow
from trading_ai.dashboard.live import LiveSource

BOOK_ENV = "TRADING_DASHBOARD_BOOK"

OUTCOMES = ("all", "win", "loss")
SIDES = ("all", "long", "short")


def _utc(ts: datetime | None) -> datetime | None:
    if ts is None:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


class DashboardData:
    """
    Read model for the dashboard.

    Parameters
    ----------
    store : TradingStore
    live  : optional LiveSource (in-process engine or the phone API with the read token)
    book  : account to show; defaults to ``$TRADING_DASHBOARD_BOOK`` or the latest run's book
    """

    def __init__(self, store: Any, live: LiveSource | None = None,
                 book: str | None = None, max_rows: int = 50_000) -> None:
        self.store = store
        self.live = live
        self._book = book or os.environ.get(BOOK_ENV) or None
        self.max_rows = max_rows

    @classmethod
    def from_env(cls, db_url: str | None = None, live: LiveSource | None = None,
                 book: str | None = None) -> DashboardData:
        from trading_ai.storage import TradingStore
        return cls(TradingStore(db_url), live=live, book=book)

    # ── books (accounts) ─────────────────────────────────────

    def books(self) -> list[str]:
        """Books seen in recent runs, newest first, without duplicates."""
        seen: list[str] = []
        for r in self.store.recent_runs(limit=200):
            if r["book"] not in seen:
                seen.append(r["book"])
        if self._book and self._book not in seen:
            seen.insert(0, self._book)
        return seen

    def default_book(self) -> str | None:
        if self._book:
            return self._book
        books = self.books()
        return books[0] if books else None

    # ── helpers ─────────────────────────────────────────────

    def _has_table(self, name: str) -> bool:
        try:
            return bool(inspect(self.store.engine).has_table(name))
        except Exception:  # noqa: BLE001
            return False

    def _live(self, method: str, *args: Any) -> Any:
        """Call the live source; None when there is none or it fails."""
        if self.live is None:
            return None
        try:
            return getattr(self.live, method)(*args)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"dashboard: live {method} failed: {exc}")
            return None

    def live_state(self) -> dict[str, Any]:
        """``{"available": bool, "source": str, "error": str | None}`` for the header."""
        if self.live is None:
            return {"available": False, "source": "database only", "error": None}
        return {"available": self.live.available(), "source": self.live.describe(),
                "error": self.live.last_error()}

    # ── cash flows (deposits / withdrawals) ─────────────────

    def flows(self, since: datetime | None = None) -> list[Flow]:
        """
        Same timing rules as ``FundingService.flows``: withdrawals count when
        submitted, deposits when settled. Read straight from the table so the
        dashboard needs no funding provider.
        """
        if not self._has_table("funding_transfers"):
            return []
        from trading_ai.funding import schema as fs
        t = fs.transfers
        stmt = select(t.c.direction, t.c.status, t.c.amount_cents,
                      t.c.created_at, t.c.updated_at).where(
            t.c.status.in_(["settled", "submitted"])).limit(self.max_rows)
        book = self.default_book()
        if book is not None:
            stmt = stmt.where(t.c.book == book)
        out: list[Flow] = []
        with self.store.engine.connect() as conn:
            for r in conn.execute(stmt).mappings():
                deposit = r["direction"] == "deposit"
                if deposit and r["status"] != "settled":
                    continue
                at = _utc(r["updated_at"] if deposit else r["created_at"])
                if at is None or (since is not None and at < since):
                    continue
                cents = int(r["amount_cents"])
                out.append(Flow(at, (cents if deposit else -cents) / 100.0))
        return out

    def interest(self, since: datetime | None = None) -> list[Flow]:
        if not self._has_table("income"):
            return []
        rows = self.store.income_rows(self.default_book(), since, source="interest")
        return [Flow(at, float(r["amount"])) for r in rows
                if (at := _utc(r["timestamp"])) is not None]

    # ── overview ────────────────────────────────────────────

    def overview(self, book: str | None, range_key: str = "1m",
                 now: datetime | None = None) -> dict[str, Any]:
        """Equity curve, daily P&L (newest last), headline KPIs and latest balance."""
        since = perf.range_start(range_key, now)
        rows = self.store.balance_history(book=book, since=since, limit=self.max_rows)
        trades = self.trades(book, since=since, limit=self.max_rows)
        flows = self.flows(since)
        curve = perf.equity_curve(rows, max_points=800)
        interest = self.interest(since)
        days = perf.daily_pnl(rows, trades, flows, interest)
        sleeve = (self.store.sleeve_symbols(book or self.default_book())
                  if self._has_table("fills") else set())
        summary = perf.performance_summary(rows, trades, flows, interest, sleeve)
        return {
            "range": range_key,
            "curve": curve,
            "drawdown": drawdown_series(curve, [*flows, *interest]),
            "daily": days[-60:],
            "summary": summary,
            "latest": self.store.latest_balance(book=book),
        }

    # ── positions ───────────────────────────────────────────

    def saved_exits(self, book: str | None) -> dict[str, dict[str, Any]]:
        """Stop/target levels the engine saved for this book, by symbol."""
        if not book or not self._has_table("protective_exits"):
            return {}
        from trading_ai.storage.exits import protective_exits as pe
        with self.store.engine.connect() as conn:
            rows = conn.execute(select(pe).where(pe.c.book == book)).mappings().all()
        from trading_ai.engine.exits import ExitLevels
        out = {}
        for r in rows:
            lv = ExitLevels(side=r["side"], stop_loss=r["stop_loss"],
                            take_profit=r["take_profit"], trail_pct=r["trail_pct"],
                            best_price=r["best_price"])
            out[r["symbol"]] = {"stop_loss": lv.effective_stop(), "take_profit": lv.take_profit}
        return out

    def positions(self, book: str | None) -> dict[str, Any]:
        """Live positions if the engine is reachable, else the last saved snapshot."""
        live = self._live("positions")
        if live is not None:
            return {"source": "live", "items": live}
        exits = self.saved_exits(book)
        items = []
        for r in self.store.current_positions(book=book):
            lv = exits.get(r["symbol"], {})
            cost = abs(r["quantity"] * r["avg_entry_price"])
            upnl = r.get("unrealised_pnl")
            items.append({
                "symbol": r["symbol"], "side": r["side"], "quantity": r["quantity"],
                "avg_entry_price": r["avg_entry_price"], "last_price": r.get("last_price"),
                "market_value": r.get("market_value"), "unrealised_pnl": upnl,
                "unrealised_pnl_pct": (upnl / cost) if upnl is not None and cost else None,
                "stop_loss": lv.get("stop_loss"), "take_profit": lv.get("take_profit"),
            })
        return {"source": "saved", "items": items}

    # ── trades ──────────────────────────────────────────────

    def trades(self, book: str | None, *, symbol: str | None = None, side: str = "all",
               outcome: str = "all", since: datetime | None = None,
               limit: int = 1_000) -> list[dict[str, Any]]:
        """Closed trades, newest first, filtered."""
        if side not in SIDES:
            raise ValueError(f"side must be one of {SIDES}")
        if outcome not in OUTCOMES:
            raise ValueError(f"outcome must be one of {OUTCOMES}")
        rows = self.store.recent_trades(limit=self.max_rows, book=book,
                                        symbol=symbol or None)
        out = []
        for r in rows:
            exit_time = _utc(r["exit_time"])
            if since is not None and exit_time is not None and exit_time < since:
                continue
            if side == "long" and r["side"] != "buy":
                continue
            if side == "short" and r["side"] == "buy":
                continue
            if outcome == "win" and r["net_pnl"] <= 0:
                continue
            if outcome == "loss" and r["net_pnl"] >= 0:
                continue
            out.append({**r, "entry_time": _utc(r["entry_time"]), "exit_time": exit_time})
            if len(out) >= limit:
                break
        return out

    def trade_symbols(self, book: str | None) -> list[str]:
        return sorted({r["symbol"] for r in self.store.recent_trades(
            limit=self.max_rows, book=book)})

    # ── risk ────────────────────────────────────────────────

    def risk(self) -> dict[str, Any]:
        """Limits always (from env when offline); breaker/usage/rejections only live."""
        live = self._live("risk")
        if live is not None:
            return {"source": "live", **live}
        from trading_ai.risk.limits import TradingLimits
        return {"source": "configured", "limits": TradingLimits.from_env().as_dict(),
                "circuit_breaker": None, "recent_rejections": [],
                "orders_last_minute": None, "orders_today": None, "gross_exposure": None}

    def status(self) -> dict[str, Any] | None:
        st: dict[str, Any] | None = self._live("status")
        return st

    # ── activity ────────────────────────────────────────────

    def activity(self, book: str | None, limit: int = 100) -> dict[str, Any]:
        """Live activity feed, or recent orders from the database when offline."""
        live = self._live("activity", limit)
        if live is not None:
            return {"source": "live", "items": live}
        items = []
        for o in self.store.recent_orders(limit=limit, book=book):
            qty = o["filled_qty"] or o["quantity"]
            price = o["filled_price"]
            msg = f"{o['side'].upper()} {qty:g} {o['symbol']} — {o['status']}"
            if price:
                msg += f" @ {price:,.2f}"
            level = "error" if o["status"] in ("rejected", "failed") else "info"
            items.append({"id": None, "at": _utc(o["created_at"]), "kind": "order",
                          "level": level, "message": msg, "symbol": o["symbol"]})
        return {"source": "orders", "items": items}

    # ── funding (read-only) ─────────────────────────────────

    def funding(self, limit: int = 100) -> dict[str, Any] | None:
        """Ledger summary and transfer history; None if funding was never set up."""
        if not self._has_table("funding_transfers"):
            return None
        from trading_ai.funding.store import FundingStore
        fstore = FundingStore(self.store.engine, book=self.default_book())
        bal = fstore.balances()
        transfers = [
            {"transfer_id": t.transfer_id, "direction": t.direction.value,
             "amount": t.amount_cents / 100.0, "currency": t.currency,
             "status": t.status.value, "provider": t.provider,
             "created_at": t.created_at, "updated_at": t.updated_at,
             "failure_reason": t.failure_reason, "requested_via": t.requested_via}
            for t in fstore.list_transfers(limit)]
        return {
            "net_deposited": bal.get("cash", 0) / 100.0,
            "pending_deposits": bal.get("transit:deposit", 0) / 100.0,
            "pending_withdrawals": bal.get("transit:withdrawal", 0) / 100.0,
            "transfers": transfers,
        }

    def audit(self, limit: int = 200, action_prefix: str | None = None) -> list[dict[str, Any]]:
        if not self._has_table("audit_log"):
            return []
        from trading_ai.funding import schema as fs
        a = fs.audit_log
        stmt = select(a).order_by(desc(a.c.id)).limit(limit)
        if action_prefix:
            stmt = stmt.where(a.c.action.startswith(action_prefix))
        with self.store.engine.connect() as conn:
            return [{**dict(r), "at": _utc(r["at"])} for r in conn.execute(stmt).mappings()]


def drawdown_series(curve: Iterable[dict[str, Any]],
                    flows: Iterable[Flow] = ()) -> list[dict[str, Any]]:
    """
    ``[{t, drawdown}]``: drawdown as a negative fraction of the running peak,
    measured on equity with deposits/withdrawals taken out (a withdrawal is
    not a loss, a deposit is not a new high).
    """
    pending = sorted((f.timestamp if f.timestamp.tzinfo else f.timestamp.replace(tzinfo=UTC),
                      f.amount) for f in flows)
    out, peak, cum, i = [], 0.0, 0.0, 0
    for p in curve:
        while i < len(pending) and pending[i][0] <= p["t"]:
            cum += pending[i][1]
            i += 1
        eq = p["equity"] - cum
        peak = max(peak, eq)
        out.append({"t": p["t"], "drawdown": (eq / peak - 1.0) if peak > 0 else 0.0})
    return out


def since_days(days: int | None, now: datetime | None = None) -> datetime | None:
    if not days:
        return None
    return (now or datetime.now(UTC)) - timedelta(days=days)
