"""
trading_ai.observability.dbcheck
================================
Invariants that must hold for any trading database, checked from the
database alone (no broker needed). Used by ``trading-ai db check`` on the live
database and by the monthly disaster-recovery drill on a restored backup.

Checks:
  schema        stored schema version equals this code's version
  audit chain   audit_log hash chain unbroken
  event chains  each book's activity chain unbroken (from its retention checkpoint)
  ledger        every funding transaction sums to zero, and all accounts sum to zero
  orders        every order has a client id, no client id repeats in a book
  fills         fills never exceed the order quantity and sum to filled_qty
Facts reported (not pass/fail): row counts and the newest record time, which
for a restored backup is the real recovery point.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, inspect, select, table
from sqlalchemy.engine import Engine

TOL = 1e-6


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""


@dataclass
class DbReport:
    checks: list[Check] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    newest_record_at: datetime | None = None

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.checks)

    @property
    def failures(self) -> list[Check]:
        return [c for c in self.checks if not c.ok]

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "checks": [asdict(c) for c in self.checks],
                "counts": self.counts,
                "newest_record_at": self.newest_record_at.isoformat()
                if self.newest_record_at else None}


def _utc(ts: Any) -> datetime | None:
    if ts is None:
        return None
    if isinstance(ts, str):
        ts = datetime.fromisoformat(ts)
    return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)


def _run(report: DbReport, name: str, fn: Any) -> None:
    try:
        ok, detail = fn()
    except Exception as exc:  # noqa: BLE001 - a crashing check is a failed check
        ok, detail = False, f"check raised {type(exc).__name__}: {exc}"
    report.checks.append(Check(name, bool(ok), detail))


def check_database(engine: Engine) -> DbReport:
    """Run every check against ``engine``. Read-only."""
    from trading_ai.storage import schema as s

    report = DbReport()
    with engine.connect() as conn:
        tables = set(inspect(conn).get_table_names())
        for t in sorted(tables):
            report.counts[t] = int(conn.execute(
                select(func.count()).select_from(table(t))).scalar_one())

    def schema_ok() -> tuple[bool, str]:
        with engine.connect() as conn:
            if "schema_info" not in tables:
                return False, "schema_info table missing"
            v = conn.execute(select(s.schema_info.c.value)
                             .where(s.schema_info.c.key == "schema_version")).scalar_one_or_none()
        if v is None:
            return False, "no schema_version row"
        return int(v) == s.SCHEMA_VERSION, f"database v{v}, code v{s.SCHEMA_VERSION}"
    _run(report, "schema version", schema_ok)

    def audit_ok() -> tuple[bool, str]:
        from trading_ai.storage.chain import verify_audit_log
        r = verify_audit_log(engine)
        return r.ok, r.summary()
    _run(report, "audit chain", audit_ok)

    def events_ok() -> tuple[bool, str]:
        from trading_ai.storage.events import books
        from trading_ai.storage.retention import verify_events
        bad, total = [], 0
        for b in books(engine):
            r = verify_events(engine, b)
            total += r.checked
            if not r.ok:
                bad.append(f"[{b}] {r.summary()}")
        return (not bad), "; ".join(bad) or f"{total} rows verified"
    _run(report, "event chains", events_ok)

    if "funding_ledger" in tables:
        def ledger_ok() -> tuple[bool, str]:
            from trading_ai.funding.schema import ledger as led
            with engine.connect() as conn:
                unbalanced = conn.execute(
                    select(led.c.txn_id).group_by(led.c.txn_id)
                    .having(func.sum(led.c.amount_cents) != 0)).scalars().all()
                total = conn.execute(select(func.coalesce(func.sum(led.c.amount_cents), 0))
                                     ).scalar_one()
            if unbalanced:
                return False, f"unbalanced transactions: {list(unbalanced)[:5]}"
            return int(total) == 0, f"accounts sum to {int(total)} cents"
        _run(report, "funding ledger", ledger_ok)

    def orders_ok() -> tuple[bool, str]:
        o = s.orders
        with engine.connect() as conn:
            rows = conn.execute(select(o.c.order_id, o.c.book, o.c.client_id)).all()
        missing = [r.order_id for r in rows if not r.client_id]
        dupes = [k for k, n in Counter((r.book, r.client_id) for r in rows
                                       if r.client_id).items() if n > 1]
        problems = []
        if missing:
            problems.append(f"{len(missing)} without client_id (e.g. {missing[:3]})")
        if dupes:
            problems.append(f"duplicate client ids {dupes[:3]}")
        return (not problems), "; ".join(problems) or f"{len(rows)} orders"
    _run(report, "order ids", orders_ok)

    def fills_ok() -> tuple[bool, str]:
        o, f = s.orders, s.fills
        with engine.connect() as conn:
            orders = conn.execute(select(o.c.order_id, o.c.quantity, o.c.filled_qty)).all()
            sums = dict(conn.execute(select(f.c.order_id, func.sum(f.c.quantity))
                                     .group_by(f.c.order_id)).all())
        bad = []
        for r in orders:
            got = float(sums.get(r.order_id) or 0.0)
            if got > float(r.quantity) + TOL or abs(got - float(r.filled_qty or 0.0)) > TOL:
                bad.append(f"{r.order_id}: fills {got:g}, filled {r.filled_qty}, qty {r.quantity}")
        known = {r.order_id for r in orders}
        orphans = [k for k in sums if k not in known]
        if orphans:
            bad.append(f"{len(orphans)} fills for unknown orders (e.g. {orphans[:3]})")
        return (not bad), "; ".join(bad[:5]) or f"{len(sums)} filled orders"
    _run(report, "fills", fills_ok)

    report.newest_record_at = newest_record(engine, tables)
    return report


def newest_record(engine: Engine, tables: set[str] | None = None) -> datetime | None:
    """Newest timestamp across the tables written every cycle or on every action."""
    from trading_ai.storage import schema as s

    candidates: list[Any] = [s.balance_snapshots.c.timestamp, s.fills.c.timestamp]
    if tables is None:
        with engine.connect() as conn:
            tables = set(inspect(conn).get_table_names())
    if "events" in tables:
        from trading_ai.storage.events import events
        candidates.append(events.c.at)
    if "audit_log" in tables:
        from trading_ai.funding.schema import audit_log
        candidates.append(audit_log.c.at)
    newest: datetime | None = None
    with engine.connect() as conn:
        for col in candidates:
            if col.table.name not in tables:
                continue
            ts = _utc(conn.execute(select(func.max(col))).scalar_one_or_none())
            if ts is not None and (newest is None or ts > newest):
                newest = ts
    return newest
