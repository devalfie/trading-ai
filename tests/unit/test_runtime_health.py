from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from trading_ai.runtime import health

T = health.Thresholds()


class FakePsutil:
    def __init__(self, free_gib: float = 100.0, available: int = 50,
                 battery: object | None = None) -> None:
        self.free, self.available, self.battery = free_gib, available, battery

    def disk_usage(self, path: str) -> SimpleNamespace:
        return SimpleNamespace(free=self.free * health.GIB)

    def virtual_memory(self) -> SimpleNamespace:
        return SimpleNamespace(available=self.available, total=100)

    def sensors_battery(self) -> object | None:
        return self.battery


def _battery(percent: float, plugged: bool) -> SimpleNamespace:
    return SimpleNamespace(percent=percent, power_plugged=plugged)


@pytest.mark.parametrize("free,status", [(100, "ok"), (3, "warn"), (0.5, "critical")])
def test_disk(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, free: float, status: str) -> None:
    monkeypatch.setattr(health, "psutil", FakePsutil(free_gib=free))
    assert health.check_disk(tmp_path / "not" / "there.db", T).status == status


def test_disk_asks_about_a_directory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class DirectoriesOnly(FakePsutil):
        def disk_usage(self, path: str) -> SimpleNamespace:
            assert Path(path).is_dir()
            return super().disk_usage(path)

    db = tmp_path / "trading.db"
    db.write_bytes(b"x")
    monkeypatch.setattr(health, "psutil", DirectoriesOnly())
    assert health.check_disk(db, T).status == "ok"


@pytest.mark.parametrize("available,status", [(40, "ok"), (8, "warn"), (2, "critical")])
def test_memory(monkeypatch: pytest.MonkeyPatch, available: int, status: str) -> None:
    monkeypatch.setattr(health, "psutil", FakePsutil(available=available))
    assert health.check_memory(T).status == status


@pytest.mark.parametrize("battery,status", [
    (None, "ok"), (_battery(10, True), "ok"),
    (_battery(80, False), "warn"), (_battery(10, False), "critical"),
])
def test_battery(monkeypatch: pytest.MonkeyPatch, battery: object, status: str) -> None:
    monkeypatch.setattr(health, "psutil", FakePsutil(battery=battery))
    assert health.check_battery(T).status == status


@pytest.mark.parametrize("drift,status", [(0.4, "ok"), (-12, "warn"), (300, "critical")])
def test_clock(drift: float, status: str) -> None:
    assert health.check_clock(T, lambda server: drift).status == status


def test_clock_offline_is_unknown_not_a_failure() -> None:
    def offline(server: str) -> float:
        raise TimeoutError

    check = health.check_clock(T, offline)
    assert check.status == "unknown"
    assert health.worst([check, health.Check("x", "warn", "")]) == "warn"


def test_database_states(tmp_path: Path) -> None:
    db = tmp_path / "odd #name.db"
    url = f"sqlite:///{db}"
    assert health.check_database(url).status == "unknown"
    sqlite3.connect(db).execute("CREATE TABLE t (x)").connection.close()
    assert health.check_database(url).status == "ok"
    db.write_bytes(b"this is not a database" * 100)
    assert health.check_database(url).status == "critical"


def test_backup_age(tmp_path: Path) -> None:
    assert health.check_backup(tmp_path, T).status == "warn"
    made = tmp_path / "trading-20260101T000000Z.sqlite.gz"
    made.write_bytes(b"x")
    assert health.check_backup(tmp_path, T).status == "ok"
    os.utime(made, (0, 0))
    assert health.check_backup(tmp_path, T).status == "critical"


def test_collect_and_write_survive_a_broken_sensor(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class Broken(FakePsutil):
        def virtual_memory(self) -> SimpleNamespace:
            raise RuntimeError("sensor")

    monkeypatch.setattr(health, "psutil", Broken())
    report = health.collect(f"sqlite:///{tmp_path / 't.db'}", tmp_path / "b",
                            offset=lambda server: 0.0)
    assert {c.name: c.status for c in report.checks}["memory"] == "unknown"
    health.write_report(report, tmp_path / "out" / "health.json")
    assert "checked_at" in (tmp_path / "out" / "health.json").read_text(encoding="utf-8")


def test_without_psutil(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(health, "psutil", None)
    assert health.check_disk(tmp_path, T).status == "unknown"
    assert health.check_memory(T).status == "unknown"
    assert health.check_battery(T).status == "unknown"
