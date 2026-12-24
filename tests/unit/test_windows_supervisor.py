"""The supervisor's decisions: paper lock, loopback, restarts, orphans, backups."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from types import ModuleType

import pytest

pytest.importorskip("psutil")
ROOT = Path(__file__).resolve().parents[2]


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "appliance_supervisor", ROOT / "deploy" / "windows" / "supervisor.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sup = _load()
from trading_ai.runtime import health  # noqa: E402

HOSTILE = {
    "TRADING_AI_MODE": "live",
    "TRADING_AI_CONFIRM_LIVE": "I_UNDERSTAND_REAL_MONEY",
    "ALPACA_BASE_URL": "https://api.alpaca.markets",
    "TRADING_API_HOST": "0.0.0.0",
    "DASHBOARD_HOST": "0.0.0.0",
}


def test_no_setting_can_start_live_trading_or_open_the_network() -> None:
    env = sup.engine_environment(HOSTILE, HOSTILE)
    assert env["TRADING_AI_CONFIRM_LIVE"] == ""   # set, so .env cannot fill it back in
    assert env["ALPACA_BASE_URL"] == sup.PAPER_URL
    assert env["TRADING_API_HOST"] == env["DASHBOARD_HOST"] == "127.0.0.1"
    cmd = sup.engine_command(HOSTILE, 8765)
    assert "--paper" in cmd and "--live" not in cmd and "--confirm-live" not in cmd
    assert cmd[cmd.index("--api-host") + 1] == "127.0.0.1"


def test_default_is_the_backtested_timeframe() -> None:
    cmd = sup.engine_command({}, 8765)
    assert cmd[cmd.index("--timeframe") + 1] == "1d"


def test_settings_become_arguments() -> None:
    cmd = sup.engine_command({"TRADING_AI_SYMBOLS": "SPY", "TRADING_AI_TIMEFRAME": "1d",
                              "TRADING_AI_TRADE": "false"}, 9000, dashboard=False)
    assert cmd[cmd.index("--symbols") + 1] == "SPY"
    assert "--no-trade" in cmd and "--with-dashboard" not in cmd
    with pytest.raises(ValueError):
        sup.engine_command({"TRADING_AI_BROKER": "somebroker"}, 9000)


def test_api_token_is_only_invented_when_none_exists() -> None:
    assert len(sup.engine_environment({}, {})["TRADING_API_TOKEN"]) >= 32
    assert "TRADING_API_TOKEN" not in sup.engine_environment({}, {"TRADING_API_TOKEN": "x" * 40})
    assert "TRADING_API_TOKEN" not in sup.engine_environment({}, {"TRADING_API_TOKEN_FILE": "t"})


def test_paper_book_only_for_the_paper_broker() -> None:
    assert sup.engine_environment({}, {})["TRADING_AI_PAPER_BOOK"] == "main"
    assert sup.engine_environment({"TRADING_AI_BROKER": "alpaca"}, {})["TRADING_AI_PAPER_BOOK"] == ""


def test_watchdog_waits_for_start_up_then_counts_failures() -> None:
    dog = sup.Watchdog(grace=100, max_failures=3)
    assert not any(dog.probe(False, t) for t in (10, 50, 99))
    assert [dog.probe(False, t) for t in (101, 131, 161)] == [False, False, True]
    dog.started()
    assert not dog.probe(True, 5)
    # once it has been healthy, the grace period no longer applies
    assert [dog.probe(False, t) for t in (35, 65, 95)] == [False, False, True]


def test_restart_delay_grows_and_resets() -> None:
    dog = sup.Watchdog(min_delay=5, max_delay=60, stable_after=600)
    assert [dog.restart_delay(1, 10) for _ in range(5)] == [5, 10, 20, 40, 60]
    assert dog.restart_delay(1, 3600) == 5
    # a dead engine's lease is soon free; an engine that keeps holding it is left alone
    assert [dog.restart_delay(sup.EXIT_LEASE_HELD, 1) for _ in range(3)] == [15, 15, 60]
    dog.restart_delay(1, 10)
    assert dog.restart_delay(sup.EXIT_LEASE_HELD, 1) == 15


def test_pid_file_recognises_only_the_same_process(tmp_path: Path) -> None:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    path = tmp_path / "engine.pid"
    try:
        sup.write_pid(path, child.pid)
        assert sup.read_pid(path) == child.pid
        path.write_text(f"{child.pid} 1.0\n", encoding="utf-8")   # a reused pid
        assert sup.read_pid(path) is None
        sup.write_pid(path, child.pid)
    finally:
        sup.kill_tree(child.pid)
        child.wait(10)
    assert sup.read_pid(path) is None


def test_stop_file_means_do_not_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "appliance.stop").write_text("", encoding="utf-8")
    s = sup.Supervisor()
    monkeypatch.setattr(s, "start_engine", lambda: pytest.fail("must not start"))
    assert s.run() == 0


def test_crashed_engine_is_restarted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    s = sup.Supervisor(watchdog=sup.Watchdog(min_delay=0.05), health_every=3600)
    monkeypatch.setattr(s, "_housekeeping", lambda: None)
    monkeypatch.setattr(sup, "send_alert", lambda *a: None)
    starts = []

    def fake_start() -> None:
        starts.append(1)
        if len(starts) == 3:
            s.stopping.set()
        # Its own process group, as start_engine gives the real engine: stopping sends
        # CTRL_BREAK on Windows, which otherwise reaches the whole console (CI's shell too).
        s.child = subprocess.Popen(
            [sys.executable, "-c", "raise SystemExit(1)"],
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        sup.write_pid(s.engine_pid, os.getpid())

    monkeypatch.setattr(s, "start_engine", fake_start)
    assert s.run() == 0
    assert len(starts) == 3 and not s.supervisor_pid.exists()


def test_daily_backup_is_taken_and_restored(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from trading_ai.storage import TradingStore

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TRADING_AI_DATABASE_URL", raising=False)
    monkeypatch.delenv("TRADING_AI_BACKUP_DIR", raising=False)
    s = sup.Supervisor()
    assert not s.backup_due(1e9)          # no database yet
    store = TradingStore("sqlite:///data/trading.db")   # still open: WAL, live writer
    try:
        assert s.backup_due(1e9)
        assert s.backup()
    finally:
        store.dispose()
    assert list((tmp_path / "data" / "backups").glob("trading-*.sqlite.gz"))
    assert not s.backup_due(1e9)          # fresh


def test_stop_request_during_start_up_waits_for_the_trading_loop() -> None:
    spec = importlib.util.spec_from_file_location(
        "appliance_entry", ROOT / "deploy" / "windows" / "engine_entry.py")
    assert spec and spec.loader
    entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry)
    ran: list[str] = []

    class Service:
        def run_forever(self) -> None:
            ran.append("loop")
            stop()                      # once running, a request interrupts at once

    stop = entry.StopRequest()
    stop.guard(Service)
    with pytest.raises(KeyboardInterrupt):
        Service().run_forever()
    assert ran == ["loop"]

    stop = entry.StopRequest()
    stop.guard(Service)
    stop()                              # still starting: held, nothing is raised
    with pytest.raises(KeyboardInterrupt):
        Service().run_forever()
    assert ran == ["loop"]              # delivered before any trading


def test_still_alive_is_sent_once_a_day_after_eight(tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    sent: list[str] = []
    monkeypatch.setattr(sup, "send_alert", lambda title, *a: sent.append(title) or True)
    monkeypatch.setattr(sup, "probe_health", lambda *a: True)
    boss = sup.Supervisor()
    report = health.Report("now", health.OK, [])
    for hour, day in ((7, 1), (8, 1), (15, 1), (9, 2)):
        boss.still_alive(report, datetime(2026, 12, day, hour).astimezone())
    assert len(sent) == 2


def test_heartbeat_pings_only_while_the_engine_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    pings: list[str] = []
    monkeypatch.setenv("TRADING_HEARTBEAT_URL", "https://example.invalid/ping")
    monkeypatch.setattr(sup, "ping_heartbeat", pings.append)
    for answering in (False, True):
        monkeypatch.setattr(sup, "probe_health", lambda *a, ok=answering: ok)
        sup.Supervisor().heartbeat()
    assert pings == ["https://example.invalid/ping"]


def test_heartbeat_refuses_plain_http() -> None:
    assert not sup.ping_heartbeat("http://example.invalid/ping")


@pytest.mark.parametrize(("leftover", "expected"), [(True, True), (False, False)])
def test_a_dead_supervisors_leftover_is_reported(
        leftover: bool, expected: bool, tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    if leftover:            # no process started at that time: it died without cleaning up
        (tmp_path / "data" / "supervisor.pid").write_text("999999999 1.0\n", encoding="utf-8")
    boss = sup.Supervisor()
    boss.stopping.set()
    monkeypatch.setattr(boss, "stop_engine", lambda: None)
    monkeypatch.setattr(boss, "_should_stop", lambda: True)
    assert boss.run() == 0
    assert boss._tell_restart is expected


def test_alerts_that_could_not_be_sent_are_sent_again(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TRADING_NOTIFY_NTFY_TOPIC", "a-topic")
    tried: list[str] = []
    online = False

    def send(title: str, *args: object) -> bool:
        tried.append(title)
        return online

    low_disk = health.Report("now", health.WARN, [health.Check("disk", health.WARN, "1 GiB")])
    monkeypatch.setattr(sup, "send_alert", send)
    monkeypatch.setattr(sup.health, "collect", lambda: low_disk)
    boss = sup.Supervisor()
    monkeypatch.setattr(boss, "still_alive", lambda report: None)
    monkeypatch.setattr(boss, "heartbeat", lambda: None)
    boss._tell_restart = True
    boss.check_health()                      # no network yet
    online = True
    boss.check_health()
    boss.check_health()                      # delivered: not repeated
    assert tried.count("Appliance disk warn") == 2
    assert tried.count("Trading laptop restarted unexpectedly") == 2
