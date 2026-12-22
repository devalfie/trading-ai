"""Tests for scripts/backup.py: retention, create/verify/restore round trip."""

from __future__ import annotations

import gzip
import importlib.util
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "backup.py"
_spec = importlib.util.spec_from_file_location("trading_backup", _PATH)
assert _spec and _spec.loader
backup = importlib.util.module_from_spec(_spec)
sys.modules["trading_backup"] = backup
_spec.loader.exec_module(backup)


def _make_db(path: Path, rows: int = 3) -> None:
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE trades (id INTEGER PRIMARY KEY, symbol TEXT, pnl REAL)")
    con.executemany("INSERT INTO trades (symbol, pnl) VALUES (?, ?)",
                    [("AAPL", float(i)) for i in range(rows)])
    con.commit()
    con.close()


def _count(path: Path) -> int:
    con = sqlite3.connect(path)
    try:
        return int(con.execute("SELECT COUNT(*) FROM trades").fetchone()[0])
    finally:
        con.close()


# ── URL parsing ──────────────────────────────────────────────


def test_parse_sqlite_relative_and_absolute() -> None:
    assert backup.parse_database_url("sqlite:///data/trading.db").path == Path("data/trading.db")
    assert backup.parse_database_url("sqlite:////var/lib/t.db").path == Path("/var/lib/t.db")


def test_parse_postgres_drops_driver() -> None:
    t = backup.parse_database_url("postgresql+psycopg://u:secret@localhost:5432/trading_ai")
    assert t.kind == "postgres"
    assert t.dsn == "postgresql://u:secret@localhost:5432/trading_ai"
    assert "secret" not in backup.redact(t.dsn)


@pytest.mark.parametrize("url", ["sqlite://", "sqlite:///:memory:", "mysql://x/y"])
def test_parse_rejects_unsupported(url: str) -> None:
    with pytest.raises(backup.BackupError):
        backup.parse_database_url(url)


# ── Retention ────────────────────────────────────────────────


def _names(start: datetime, days: int, per_day: int = 1) -> list[str]:
    out = []
    for d in range(days):
        for h in range(per_day):
            out.append(backup.backup_name("sqlite", start + timedelta(days=d, hours=h)))
    return out


def test_keeps_newest_per_day_for_seven_days() -> None:
    names = _names(datetime(2026, 12, 1, 2, 30, tzinfo=UTC), days=10, per_day=3)
    keep = backup.select_keep(names, daily=7, weekly=0)
    assert len(keep) == 7
    # newest of each day = the hour+2 entry
    assert backup.backup_name("sqlite", datetime(2026, 12, 10, 4, 30, tzinfo=UTC)) in keep
    assert backup.backup_name("sqlite", datetime(2026, 12, 10, 2, 30, tzinfo=UTC)) not in keep


def test_keeps_four_weeklies_beyond_dailies() -> None:
    names = _names(datetime(2026, 10, 1, 2, 30, tzinfo=UTC), days=60)
    keep = backup.select_keep(names, daily=7, weekly=4)
    stamps = sorted(backup.parse_stamp(n) for n in keep)
    weeks = {s.isocalendar()[:2] for s in stamps}
    assert len(weeks) == 4
    # 7 dailies span at most 2 ISO weeks, so at least 2 extra weekly picks
    assert 9 <= len(keep) <= 11
    assert stamps[-1] == datetime(2026, 11, 29, 2, 30, tzinfo=UTC)


def test_retention_ignores_foreign_files() -> None:
    assert backup.select_keep(["notes.txt", "trading-bad.sqlite.gz"]) == set()


# ── Round trip ───────────────────────────────────────────────


def test_create_verify_restore_round_trip(tmp_path: Path) -> None:
    db = tmp_path / "data" / "trading.db"
    db.parent.mkdir()
    _make_db(db, rows=5)
    target = backup.parse_database_url(f"sqlite:///{db}")
    bdir = tmp_path / "backups"

    made = backup.create_backup(target, bdir)
    assert made.name.endswith(".sqlite.gz")
    if sys.platform != "win32":   # Windows has no POSIX modes; install.ps1 sets ACLs
        assert (made.stat().st_mode & 0o777) == 0o600
    assert backup.verify_backup(made) == {"trades": 5}

    # Data changes after the backup (simulate a bad day)...
    con = sqlite3.connect(db)
    con.execute("DELETE FROM trades")
    con.commit()
    con.close()
    assert _count(db) == 0

    kept = backup.restore_backup(made, target)
    assert _count(db) == 5
    assert kept is not None and kept.exists() and _count(kept) == 0


def test_backup_is_consistent_with_open_writer(tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    _make_db(db, rows=1)
    writer = sqlite3.connect(db)
    writer.execute("INSERT INTO trades (symbol, pnl) VALUES ('MSFT', 1.0)")
    writer.commit()  # committed but still in the WAL, not checkpointed
    target = backup.parse_database_url(f"sqlite:///{db}")
    made = backup.create_backup(target, tmp_path / "b")
    writer.close()
    assert backup.verify_backup(made) == {"trades": 2}


def test_tampered_backup_is_refused(tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    _make_db(db)
    target = backup.parse_database_url(f"sqlite:///{db}")
    made = backup.create_backup(target, tmp_path / "b")
    with made.open("ab") as f:
        f.write(b"x")
    with pytest.raises(backup.BackupError, match="Checksum"):
        backup.verify_backup(made)
    with pytest.raises(backup.BackupError, match="Checksum"):
        backup.restore_backup(made, target)
    assert _count(db) == 3  # live data untouched


def test_corrupt_payload_never_replaces_live_db(tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    _make_db(db)
    target = backup.parse_database_url(f"sqlite:///{db}")
    bad = tmp_path / "b" / backup.backup_name("sqlite", datetime(2026, 1, 1, tzinfo=UTC))
    bad.parent.mkdir()
    with gzip.open(bad, "wb") as f:
        f.write(b"definitely not sqlite" * 100)
    backup.write_checksum(bad)
    with pytest.raises((backup.BackupError, sqlite3.DatabaseError)):
        backup.restore_backup(bad, target)
    assert _count(db) == 3


def test_prune_removes_old_and_sidecars(tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    _make_db(db)
    target = backup.parse_database_url(f"sqlite:///{db}")
    bdir = tmp_path / "b"
    start = datetime(2026, 12, 1, 2, 30, tzinfo=UTC)
    for d in range(10):
        backup.create_backup(target, bdir, now=start + timedelta(days=d))
    (bdir / "README.txt").write_text("leave me")
    removed = backup.prune(bdir, daily=7, weekly=0)
    assert len(removed) == 3
    assert len(backup.list_backups(bdir)) == 7
    assert len(list(bdir.glob("*.sha256"))) == 7
    assert (bdir / "README.txt").exists()


def test_cli_restore_needs_yes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "t.db"
    _make_db(db)
    args = ["--db", f"sqlite:///{db}", "--dir", str(tmp_path / "b")]
    assert backup.main([*args, "create"]) == 0
    assert backup.main([*args, "restore", "latest", "--api-port", "1"]) == 1
    assert "--yes" in capsys.readouterr().err
    assert backup.main([*args, "restore", "latest", "--yes", "--api-port", "1"]) == 0


def test_kind_mismatch_refused(tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    _make_db(db)
    made = backup.create_backup(backup.parse_database_url(f"sqlite:///{db}"), tmp_path / "b")
    pg = backup.parse_database_url("postgresql://u@localhost/x")
    with pytest.raises(backup.BackupError, match="SQLite backup"):
        backup.restore_backup(made, pg)


def test_seconds_until_wraps_to_tomorrow() -> None:
    now = datetime(2026, 12, 20, 3, 0, tzinfo=UTC)
    assert backup.seconds_until("02:30", now) == pytest.approx(23.5 * 3600)
    assert backup.seconds_until("03:30", now) == pytest.approx(1800)


def test_latest_backup_is_copied_elsewhere_and_checked(tmp_path: Path) -> None:
    mod = backup
    local, other = tmp_path / "backups", tmp_path / "usb"
    local.mkdir()
    name = mod.backup_name("sqlite", datetime(2026, 12, 22, tzinfo=UTC))
    (local / name).write_bytes(b"data")
    mod.write_checksum(local / name)
    with pytest.raises(mod.BackupError, match="not there"):
        mod.copy_latest(local, other, 7, 4)
    assert not other.exists()
    other.mkdir()
    dest = mod.copy_latest(local, other, 7, 4)
    assert dest.read_bytes() == b"data"
    mod.check_checksum(dest)
