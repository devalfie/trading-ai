"""Durable activity history and hash chains on events and audit_log."""

from __future__ import annotations

import sqlite3

from click.testing import CliRunner
from sqlalchemy import create_engine, inspect, text

from trading_ai.cli.audit import audit as audit_cli
from trading_ai.engine.activity import ActivityLog
from trading_ai.funding.store import FundingStore
from trading_ai.storage import chain
from trading_ai.storage.audit import AuditLog
from trading_ai.storage.events import EventStore, books


def _db(tmp_path, name="t.db"):
    return create_engine(f"sqlite:///{tmp_path / name}")


# ── chain helpers ───────────────────────────────────────────

def test_canonical_is_stable_for_naive_and_aware_utc() -> None:
    from datetime import UTC, datetime
    aware = datetime(2026, 12, 20, 3, 0, 0, 123456, tzinfo=UTC)
    naive = aware.replace(tzinfo=None)
    assert chain.canonical({"at": aware, "b": 1}) == chain.canonical({"b": 1, "at": naive})


def test_verify_rows_reports_legacy_and_breaks() -> None:
    fields = ("id", "v")
    rows, prev = [{"id": 1, "v": "old", "hash": None, "prev_hash": None}], chain.GENESIS
    for i in range(2, 5):
        h = chain.link_hash(prev, {"id": i, "v": f"x{i}"})
        rows.append({"id": i, "v": f"x{i}", "prev_hash": prev, "hash": h})
        prev = h
    ok = chain.verify_rows(rows, fields)
    assert ok.ok and ok.checked == 3 and ok.legacy == 1 and ok.head == prev
    rows[2]["v"] = "tampered"
    bad = chain.verify_rows(rows, fields)
    assert not bad.ok and bad.bad_id == 3 and "changed" in bad.reason
    rows[2]["v"] = "x3"
    del rows[2]
    gone = chain.verify_rows(rows, fields)
    assert not gone.ok and gone.bad_id == 4 and "removed" in gone.reason


# ── events + ActivityLog ────────────────────────────────────

def test_activity_survives_restart_and_ids_keep_increasing(tmp_path) -> None:
    eng = _db(tmp_path)
    log = ActivityLog()
    log.attach_store(EventStore(eng, "book"))
    first = [log.record("signal", f"s{i}", symbol="AAPL", confidence=0.5) for i in range(5)]

    restarted = ActivityLog()
    restarted.attach_store(EventStore(eng, "book"))
    got = restarted.recent(limit=10)
    assert [a.id for a in got] == [a.id for a in reversed(first)]
    assert got[0].data == {"confidence": 0.5} and got[0].symbol == "AAPL"
    new = restarted.record("pause", "paused", level="warning")
    assert new.id > first[-1].id
    assert [a.message for a in restarted.recent(after_id=first[-1].id)] == ["paused"]
    assert EventStore(eng, "book").verify().checked == 6


def test_after_id_older_than_memory_reads_database(tmp_path) -> None:
    eng = _db(tmp_path)
    log = ActivityLog(maxlen=3)
    log.attach_store(EventStore(eng, "b"))
    items = [log.record("order", f"o{i}") for i in range(8)]
    # Memory only has the last 3, but the phone last saw item 1.
    got = log.recent(limit=50, after_id=items[1].id)
    assert [a.message for a in got] == [f"o{i}" for i in range(7, 1, -1)]
    # Without a store the old in-memory behaviour holds.
    plain = ActivityLog(maxlen=3)
    for i in range(5):
        plain.record("order", f"p{i}")
    assert len(plain.recent(limit=50)) == 3


def test_books_are_separate_chains(tmp_path) -> None:
    eng = _db(tmp_path)
    for b in ("a", "b"):
        log = ActivityLog()
        log.attach_store(EventStore(eng, b))
        log.record("signal", f"hello {b}")
    assert books(eng) == ["a", "b"]
    assert EventStore(eng, "a").recent()[0].message == "hello a"
    assert all(EventStore(eng, b).verify().ok for b in ("a", "b"))


def test_store_failure_does_not_block_recording(tmp_path) -> None:
    class Broken(EventStore):
        def append(self, item):  # type: ignore[no-untyped-def]
            raise RuntimeError("disk full")

    log = ActivityLog()
    log.attach_store(Broken(_db(tmp_path), "b"))
    item = log.record("kill", "kill switch")
    assert log.recent(1)[0].id == item.id


def test_tampered_event_detected_by_cli(tmp_path) -> None:
    path = tmp_path / "t.db"
    eng = _db(tmp_path)
    log = ActivityLog()
    log.attach_store(EventStore(eng, "book"))
    for i in range(3):
        log.record("order", f"BUY {i}")
    AuditLog(eng).record("cli", "control.pause")
    eng.dispose()

    url = f"sqlite:///{path}"
    ok = CliRunner().invoke(audit_cli, ["verify", "--db", url])
    assert ok.exit_code == 0, ok.output
    assert "3 rows verified" in ok.output

    con = sqlite3.connect(path)
    con.execute("UPDATE events SET message='SELL 1' WHERE message='BUY 1'")
    con.commit()
    con.close()
    bad = CliRunner().invoke(audit_cli, ["verify", "--db", url])
    assert bad.exit_code == 1
    assert "BROKEN" in bad.output


# ── audit_log chain (v4) ────────────────────────────────────

def test_audit_log_is_chained_and_tamper_evident(tmp_path) -> None:
    eng = _db(tmp_path)
    log = AuditLog(eng)
    for action in ("control.pause", "control.resume", "control.kill"):
        log.record("phone-control", action, target="book", note="x")
    report = chain.verify_audit_log(eng)
    assert report.ok and report.checked == 3
    assert [e["action"] for e in log.entries()] == ["control.kill", "control.resume", "control.pause"]

    with eng.begin() as conn:
        conn.execute(text("UPDATE audit_log SET result='refused' WHERE action='control.resume'"))
    assert not chain.verify_audit_log(eng).ok
    with eng.begin() as conn:
        conn.execute(text("UPDATE audit_log SET result='ok' WHERE action='control.resume'"))
        conn.execute(text("DELETE FROM audit_log WHERE action='control.pause'"))
    broken = chain.verify_audit_log(eng)
    assert not broken.ok and "removed" in broken.reason


def test_audit_inside_caller_transaction_is_chained(tmp_path) -> None:
    eng = _db(tmp_path)
    fs = FundingStore(eng)
    with eng.begin() as conn:
        fs.audit("phone-funding", "funding.request", "ok", "t1", conn=conn, amount=5)
        fs.audit("phone-funding", "funding.confirm", "ok", "t1", conn=conn)
    assert chain.verify_audit_log(eng).checked == 2


def test_old_audit_table_gets_columns_and_legacy_rows_are_kept(tmp_path) -> None:
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, at DATETIME NOT NULL,"
                " actor VARCHAR(64) NOT NULL, action VARCHAR(64) NOT NULL, target VARCHAR(128),"
                " result VARCHAR(16) NOT NULL, detail TEXT)")
    con.execute("INSERT INTO audit_log (at, actor, action, result, detail) "
                "VALUES ('2026-12-19 10:00:00', 'cli', 'control.pause', 'ok', '{}')")
    con.commit()
    con.close()
    eng = create_engine(f"sqlite:///{path}")
    AuditLog(eng).record("cli", "control.resume")
    cols = {c["name"] for c in inspect(eng).get_columns("audit_log")}
    assert {"prev_hash", "hash"} <= cols
    report = chain.verify_audit_log(eng)
    assert report.ok and report.legacy == 1 and report.checked == 1


def test_v4_step_skips_missing_table(tmp_path) -> None:
    eng = _db(tmp_path)
    with eng.begin() as conn:
        chain._v4_audit_hash_chain(conn)       # no audit_log yet: no error
    assert not inspect(eng).has_table("audit_log")
    assert chain.verify_audit_log(eng).ok
