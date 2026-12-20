"""Storage, migrations, lease and hash chains on Postgres."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, text, update

from trading_ai.engine.activity import Activity
from trading_ai.funding import schema as fs
from trading_ai.funding.store import FundingStore
from trading_ai.observability.dbcheck import check_database
from trading_ai.runtime.lease import EngineLease, LeaseHeldError
from trading_ai.storage import TradingStore
from trading_ai.storage import schema as s
from trading_ai.storage.chain import verify_audit_log
from trading_ai.storage.events import EventStore


def test_fresh_database_gets_current_schema(pg_url: str) -> None:
    store = TradingStore(pg_url)
    try:
        assert store.dialect == "postgresql"
        with store.engine.connect() as conn:
            v = conn.execute(text("SELECT value FROM schema_info WHERE key='schema_version'"))
            assert int(v.scalar_one()) == s.SCHEMA_VERSION
        report = check_database(store.engine)
        assert report.ok, report.to_dict()
    finally:
        store.dispose()
    # Opening again is a no-op (no duplicate version rows, no migration errors).
    TradingStore(pg_url).dispose()


def test_old_schema_is_migrated(pg_url: str) -> None:
    store = TradingStore(pg_url)
    with store.engine.begin() as conn:
        conn.execute(text("ALTER TABLE orders DROP COLUMN client_id"))
        conn.execute(text("ALTER TABLE orders DROP COLUMN strategy_id"))
        conn.execute(text("ALTER TABLE fills DROP COLUMN strategy_id"))
        conn.execute(text("UPDATE schema_info SET value='1' WHERE key='schema_version'"))
    store.dispose()
    store = TradingStore(pg_url)          # runs v2..current
    try:
        with store.engine.connect() as conn:
            cols = {r[0] for r in conn.execute(text(
                "SELECT column_name FROM information_schema.columns WHERE table_name='orders'"))}
        assert {"client_id", "strategy_id"} <= cols
        assert check_database(store.engine).ok
    finally:
        store.dispose()


def test_money_round_trip_keeps_cents(pg_url: str) -> None:
    store = TradingStore(pg_url)
    try:
        store.record_balance(run_id="r", book="paper:main", broker="paper", cash=1234.56,
                             equity=100_000.01, buying_power=None, open_positions=0)
        latest = store.latest_balance("paper:main")
        assert latest is not None
        assert float(latest["equity"]) == pytest.approx(100_000.01, abs=1e-9)
        assert float(latest["cash"]) == pytest.approx(1234.56, abs=1e-9)
    finally:
        store.dispose()


def test_advisory_lease_is_exclusive_across_connections(pg_url: str) -> None:
    a_eng, b_eng = create_engine(pg_url), create_engine(pg_url)
    try:
        a = EngineLease(a_eng, "paper:main")
        b = EngineLease(b_eng, "paper:main")
        other = EngineLease(b_eng, "paper:other")
        a.acquire()
        with pytest.raises(LeaseHeldError):
            b.acquire()
        other.acquire()                    # different book: no conflict
        a.release()
        b.acquire()                        # free again once released
        b.release()
        other.release()
    finally:
        a_eng.dispose()
        b_eng.dispose()


def test_lease_freed_when_holder_connection_dies(pg_url: str) -> None:
    a_eng, b_eng = create_engine(pg_url), create_engine(pg_url)
    try:
        a = EngineLease(a_eng, "paper:main")
        a.acquire()
        # The engine process dies: Postgres ends its session, which frees the lock.
        with b_eng.connect() as conn:
            killed = conn.execute(text(
                "SELECT pg_terminate_backend(pid) FROM pg_locks "
                "WHERE locktype = 'advisory' AND pid <> pg_backend_pid()")).scalars().all()
        assert killed == [True]
        b = EngineLease(b_eng, "paper:main")
        b.acquire()
        b.release()
    finally:
        a_eng.dispose()
        b_eng.dispose()


def test_chains_detect_tampering_on_postgres(pg_url: str) -> None:
    store = TradingStore(pg_url)
    try:
        fstore = FundingStore(store.engine)
        for action in ("control.pause", "control.resume", "control.kill"):
            fstore.audit("phone", action, "ok")
        ev = EventStore(store.engine, "paper:main")
        for i in range(1, 4):
            ev.append(Activity(i, datetime.now(UTC), "order", "info", f"m{i}"))
        assert verify_audit_log(store.engine).ok
        assert ev.verify().ok and ev.verify().checked == 3
        with store.engine.begin() as conn:
            conn.execute(update(fs.audit_log).where(fs.audit_log.c.action == "control.resume")
                         .values(actor="attacker"))
        report = verify_audit_log(store.engine)
        assert not report.ok
        assert {c.name: c.ok for c in check_database(store.engine).checks}["audit chain"] is False
    finally:
        store.dispose()
