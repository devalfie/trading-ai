"""A damaged database must stop trading, not start a fresh account (audit gap 2)."""

from __future__ import annotations

import json
import socket
import sqlite3
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner, Result
from fastapi.testclient import TestClient

import trading_ai.main as main_module
from deploy.windows import supervisor
from scripts import backup
from tests.unit.test_exit_checks_between_bars import check, setup
from trading_ai.api.app import create_app
from trading_ai.api.config import ApiSettings
from trading_ai.notify.ntfy import NtfyNotifier
from trading_ai.research.store import ResearchStore
from trading_ai.runtime import health
from trading_ai.runtime.lease import EngineLease, engine_lease
from trading_ai.runtime.service import TradingService
from trading_ai.storage import DatabaseDamagedError, TradingStore
from trading_ai.storage.integrity import running_problem, sqlite_damage

FORWARD_REPORT = Path(__file__).resolve().parents[2] / "scripts" / "forward_report.py"
GARBAGE = b"this is not a database" * 500


def _rot(db: Path) -> None:
    """Wreck every page but the first: it still opens, and only a full check notices."""
    raw = bytearray(db.read_bytes())
    raw[4096:] = b"\xa5" * (len(raw) - 4096)
    db.write_bytes(bytes(raw))


def _replace(db: Path, content: bytes) -> None:
    """New file contents, without the old journal that SQLite would recover from."""
    for suffix in ("-wal", "-shm"):
        db.with_name(db.name + suffix).unlink(missing_ok=True)
    db.write_bytes(content)


def _healthy(db: Path) -> None:
    TradingStore(f"sqlite:///{db}").dispose()
    with sqlite3.connect(db) as con:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()


# ── the file check ──────────────────────────────────────────


def test_first_run_with_no_file_works(tmp_path: Path) -> None:
    db = tmp_path / "new" / "t.db"
    assert sqlite_damage(db) is None
    _healthy(db)
    assert sqlite_damage(db) is None
    TradingStore(f"sqlite:///{db}").dispose()       # and it opens again


@pytest.mark.parametrize("kind", ["garbage", "empty", "rotten", "truncated"])
def test_damaged_file_is_refused_and_left_as_it_was(kind: str, tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    _healthy(db)
    if kind == "garbage":
        db.write_bytes(GARBAGE)
    elif kind == "empty":
        db.write_bytes(b"")
    elif kind == "rotten":
        _rot(db)
    else:
        db.write_bytes(db.read_bytes()[: db.stat().st_size // 2])
    before = db.read_bytes()
    with pytest.raises(DatabaseDamagedError):
        TradingStore(f"sqlite:///{db}")
    assert db.read_bytes() == before
    assert health.check_database(f"sqlite:///{db}").status == "critical"


def test_missing_file_with_changes_left_behind_is_not_a_first_run(tmp_path: Path) -> None:
    (tmp_path / "t.db-wal").write_bytes(b"recent trades")
    with pytest.raises(DatabaseDamagedError, match="missing"):
        TradingStore(f"sqlite:///{tmp_path / 't.db'}")
    assert (tmp_path / "t.db-wal").read_bytes() == b"recent trades"


def test_a_busy_database_is_not_called_damaged(tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    _healthy(db)
    con = sqlite3.connect(db)
    con.execute("BEGIN IMMEDIATE")
    try:
        assert sqlite_damage(db) is None
    finally:
        con.close()


# ── starting the engine ─────────────────────────────────────


@pytest.fixture
def started(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[TradingService]:
    """Services that got as far as trading, in a scratch folder with synthetic prices."""
    services: list[TradingService] = []

    def run_once(self: TradingService) -> None:
        services.append(self)
        raise KeyboardInterrupt

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(TradingService, "run_forever", run_once)
    monkeypatch.setenv("TRADING_AI_DATA_PROVIDER", "synthetic")
    monkeypatch.setenv("TRADING_AI_DATABASE_URL", f"sqlite:///{tmp_path / 't.db'}")
    return services


@pytest.fixture
def pushed(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    alerts: list[Any] = []
    fake = SimpleNamespace(send=lambda alert: alerts.append(alert) or True)
    monkeypatch.setattr(NtfyNotifier, "from_env", classmethod(lambda cls, *a, **k: fake))
    return alerts


def _run(*extra: str) -> Result:
    return CliRunner().invoke(main_module.cli, ["run", "--symbols", "AAPL", *extra])


@pytest.mark.parametrize("args", [
    ("--paper-book", "main"), (), ("--paper-book", "main", "--standby")])
def test_engine_refuses_a_damaged_database_and_alerts(
        args: tuple[str, ...], tmp_path: Path, started: list[Any], pushed: list[Any]) -> None:
    db = tmp_path / "t.db"
    db.write_bytes(GARBAGE)
    result = _run(*args)
    assert result.exit_code == 1, result.output
    assert "Not trading" in result.output and not started
    assert db.read_bytes() == GARBAGE
    assert [a.priority for a in pushed] == ["urgent"]
    assert str(tmp_path) not in pushed[0].message
    _run(*args)                             # the supervisor's next try
    assert len(pushed) == 1                 # does not alert again so soon


def test_engine_runs_on_a_first_start_and_after_a_repair(
        tmp_path: Path, started: list[Any], pushed: list[Any]) -> None:
    db = tmp_path / "t.db"
    assert _run("--paper-book", "main").exit_code == 0 and len(started) == 1
    started[0].recorder.store.dispose()
    good = db.read_bytes()
    _replace(db, GARBAGE)
    assert _run("--paper-book", "main").exit_code == 1 and len(started) == 1
    _replace(db, good)
    assert _run("--paper-book", "main").exit_code == 0 and len(started) == 2
    started[1].recorder.store.dispose()
    _replace(db, GARBAGE)
    _run("--paper-book", "main")
    assert len(pushed) == 2                 # a new fault alerts at once


def test_no_db_is_still_a_deliberate_choice(tmp_path: Path, started: list[Any]) -> None:
    (tmp_path / "t.db").write_bytes(GARBAGE)
    assert _run("--no-db").exit_code == 0 and len(started) == 1


@pytest.mark.parametrize("target", [
    "trading_ai.storage.engine_state.EngineStateStore.load",
    "trading_ai.storage.engine_state.EngineStateStore.load_baselines",
    "trading_ai.storage.engine_state.EngineStateStore.load_marks",
    "trading_ai.storage.exits.ExitStore.load",
    "trading_ai.storage.store.TradingStore.fills_for_book",
    "trading_ai.storage.store.TradingStore.start_run",
    "trading_ai.runtime.lease.EngineLease.acquire",
    "trading_ai.controls.LimitOverrideStore.create_tables",
])
def test_engine_refuses_when_saved_safety_state_cannot_be_used(
        target: str, started: list[Any], pushed: list[Any],
        monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_: Any, **__: Any) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(target, broken)
    result = _run("--paper-book", "main")
    assert result.exit_code == 1 and not started, result.output
    assert len(pushed) == 1


# ── the file is gone, but it was backed up ──────────────────


def _backed_up(folder: Path) -> None:
    (folder / "data" / "backups").mkdir(parents=True)
    (folder / "data" / "backups" / "trading-20261229T023000Z.sqlite.gz").write_bytes(b"x")


def test_lost_database_is_not_a_first_run(
        tmp_path: Path, started: list[Any], pushed: list[Any]) -> None:
    db = tmp_path / "t.db"
    _backed_up(tmp_path)
    assert health.check_database(f"sqlite:///{db}").status == "critical"
    # Another command must not create the file and so make the next start look healthy.
    assert CliRunner().invoke(main_module.cli, ["history"]).exit_code != 0
    for job in ("record", "report", "adopt"):       # the supervisor and setup run these
        done = subprocess.run([sys.executable, str(FORWARD_REPORT), job], cwd=tmp_path,
                              capture_output=True, text=True, encoding="utf-8")
        assert done.returncode == 1 and "missing" in done.stderr, done.stderr
    with pytest.raises(DatabaseDamagedError):
        ResearchStore()
    assert not db.exists()
    result = _run("--paper-book", "main")
    assert result.exit_code == 1 and not started and "db new" in result.output
    assert len(pushed) == 1 and not db.exists()

    assert CliRunner().invoke(main_module.cli, ["db", "new"]).exit_code == 0
    assert _run("--paper-book", "main").exit_code == 0 and len(started) == 1


def test_db_new_never_replaces_a_file(tmp_path: Path, started: list[Any]) -> None:
    (tmp_path / "t.db").write_bytes(GARBAGE)
    assert CliRunner().invoke(main_module.cli, ["db", "new"]).exit_code == 1
    assert (tmp_path / "t.db").read_bytes() == GARBAGE
    (tmp_path / "t.db").rename(tmp_path / "t.db-wal")        # nor changes left behind
    assert CliRunner().invoke(main_module.cli, ["db", "new"]).exit_code == 1
    assert (tmp_path / "t.db-wal").read_bytes() == GARBAGE


def test_backups_say_nothing_about_another_database(tmp_path: Path, started: list[Any]) -> None:
    _backed_up(tmp_path)
    TradingStore(f"sqlite:///{tmp_path / 'scratch.db'}").dispose()


# ── damage while running ────────────────────────────────────


def test_damage_while_running_pauses_alerts_and_fails_the_health_check(
        tmp_path: Path, started: list[TradingService]) -> None:
    db = tmp_path / "t.db"
    _run("--paper-book", "main")
    service, engine = started[0], started[0].engine
    service.lease.acquire()                 # the stubbed run let go of it on its way out
    client = TestClient(create_app(engine, ApiSettings(token="r" * 40)),
                        client=("127.0.0.1", 5000))
    service.check_database()
    assert client.get("/healthz").status_code == 200 and not engine.is_paused

    service.recorder.store.dispose()
    good = db.read_bytes()
    _replace(db, GARBAGE)
    for _ in range(2):
        service.check_database()
    assert engine.is_paused
    answer = client.get("/healthz")
    assert answer.status_code == 503 and answer.json()["loop"] == "running"
    critical = [i for i in engine.activity.recent() if i.level == "critical"]
    assert len(critical) == 1 and "damaged" in critical[0].message

    engine.resume()                         # can't be waved through
    service.check_database()
    assert engine.is_paused
    service.recorder.sync = lambda broker: pytest.fail("wrote to a damaged file")
    service.housekeeping()

    service.recorder.store.dispose()
    _replace(db, good)
    service.check_database()
    assert client.get("/healthz").status_code == 200
    assert engine.is_paused                 # a person decides when to trade again


def test_unreachable_database_is_unhealthy_but_does_not_pause(
        started: list[TradingService], monkeypatch: pytest.MonkeyPatch) -> None:
    _run("--paper-book", "main")
    service = started[0]
    monkeypatch.setattr("trading_ai.runtime.service.running_problem",
                        lambda *a: ("it cannot be reached", False))
    service.check_database()
    assert service.engine.database_problem and not service.engine.is_paused


@pytest.mark.parametrize(("what", "sells"), [
    ("damaged", True), ("unreachable", False), ("back again", False), ("taken", False)])
def test_stops_after_the_lease_ran_out(what: str, sells: bool, tmp_path: Path,
                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """The lease lives in the database, so it runs out soon after the file breaks."""
    svc, broker, _, clock = setup(price=80.0)       # the stop is at 95
    db = tmp_path / "t.db"
    store = TradingStore(f"sqlite:///{db}")
    svc.recorder = SimpleNamespace(store=store, sync=lambda broker: None)
    lease = svc.lease = EngineLease(store.engine, "b", ttl_seconds=0.3)
    lease.acquire()
    svc.check_database()
    assert svc.engine.database_problem is None
    if what == "damaged":
        store.dispose()
        _replace(db, GARBAGE)
    elif what == "taken":
        with store.engine.begin() as conn:
            conn.execute(engine_lease.update().values(owner="someone else"))
        store.dispose()
    else:
        def down() -> None:
            raise OSError("no route to host")
        monkeypatch.setattr(lease, "renew", down)
        if what == "unreachable":
            monkeypatch.setattr("trading_ai.runtime.service.running_problem",
                                lambda *a: ("it cannot be reached", False))
    lost = threading.Event()
    lease.start_heartbeat(on_lost=lambda why: lost.set())
    assert lost.wait(10) and not lease.held
    if what == "taken":
        store.dispose()
        _replace(db, GARBAGE)       # even then: the other engine may still be watching
    try:
        sold = [*check(svc, clock), *check(svc, clock)]
        assert sold == (["AAPL"] if sells else [])
        client = TestClient(create_app(svc.engine, ApiSettings(token="r" * 40)),
                            client=("127.0.0.1", 5000))
        answer = client.get("/healthz")
        assert answer.status_code == 503
        # "running" keeps the supervisor's hands off, so only while stops are watched.
        assert ("loop" in answer.json()) is sells
    finally:
        lease.stop_heartbeat()


def test_running_problem_notices_a_deleted_file(tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    _healthy(db)
    store = TradingStore(f"sqlite:///{db}")
    assert running_problem(store.engine, store.url) is None
    store.dispose()
    db.unlink()
    assert running_problem(store.engine, store.url) == ("the file is gone", True)
    assert not db.exists()                  # looking must not create a new one


# ── what reads /healthz ─────────────────────────────────────


@pytest.mark.parametrize(("body", "left_alone"), [
    ({"status": "database unusable", "loop": "running"}, True),
    ({"status": "engine loop stalled"}, False),
])
def test_supervisor_restarts_a_hung_engine_but_not_one_watching_stops(
        body: dict[str, str], left_alone: bool) -> None:
    class Unhealthy(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(503)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *_: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Unhealthy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        assert supervisor.probe_health(port) is False
        assert supervisor.loop_running(port) is left_alone
        assert backup.api_is_up(port)       # a restore must not run under it
    finally:
        server.shutdown()
        server.server_close()
    assert supervisor.loop_running(port) is False


def test_a_malformed_health_reply_does_not_stop_the_supervisor() -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        def answer() -> None:
            for _ in range(3):
                conn, _peer = server.accept()
                with conn:
                    conn.recv(1024)
                    conn.sendall(b"nonsense\r\n\r\n")
        threading.Thread(target=answer, daemon=True).start()
        port = server.getsockname()[1]
        assert supervisor.probe_health(port) is False
        assert supervisor.loop_running(port) is False
        assert backup.api_is_up(port)       # something is there


def test_restore_keeps_the_damaged_file_and_its_unsaved_changes(tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    _healthy(db)
    target = backup.Target(kind="sqlite", path=db)
    saved = backup.create_backup(target, tmp_path / "backups")
    db.write_bytes(GARBAGE)
    (tmp_path / "t.db-wal").write_bytes(b"recent trades")
    kept = backup.restore_backup(saved, target)
    assert kept is not None and kept.read_bytes() == GARBAGE
    assert kept.with_name(kept.name + "-wal").read_bytes() == b"recent trades"
    assert not (tmp_path / "t.db-wal").exists()      # it belongs to the damaged file
    assert sqlite_damage(db) is None
