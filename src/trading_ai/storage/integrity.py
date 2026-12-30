"""
Is the trading database usable? Checked before the engine opens it, and again
while it runs, because a fresh start on a damaged file would forget the account,
its stops, a saved pause and the loss limits.

Nothing here writes to the file.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import Engine, make_url

# The file could not be examined (locked, read-only folder, crash recovery still
# to do). That says nothing about damage: the normal open decides.
_CANNOT_TELL = {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_READONLY,
                sqlite3.SQLITE_CANTOPEN}


class DatabaseDamagedError(RuntimeError):
    """The database file exists but can't be trusted. It is left exactly as it was."""


def sqlite_file(url: str) -> Path | None:
    """The file behind a SQLite URL, or None (other database, in memory)."""
    parsed = make_url(url)
    name = parsed.database
    if (parsed.get_backend_name() != "sqlite" or not name or name == ":memory:"
            or name.startswith("file:")):
        return None
    return Path(name)


def sqlite_damage(path: Path) -> str | None:
    """What is wrong with the file, or None (healthy, no database yet, or can't tell)."""
    try:
        if not path.exists():
            wal = path.with_name(path.name + "-wal")
            if wal.exists() and wal.stat().st_size:
                return (f"the file is missing, but its unsaved changes ({wal.name}) "
                        "are still there")
            return None
        if path.stat().st_size == 0:
            return "the file is empty"
    except OSError:
        return None
    try:
        uri = path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=30)) as con:
            row = con.execute("PRAGMA quick_check(1)").fetchone()
    except sqlite3.Error as exc:
        # The low byte is the primary code; the rest is detail.
        if (getattr(exc, "sqlite_errorcode", 0) & 0xFF) in _CANNOT_TELL:
            return None
        return f"the file cannot be read ({exc})"
    if not row or row[0] != "ok":
        return f"the file failed its integrity check ({row[0] if row else 'no answer'})"
    return None


def vanished(path: Path, backup_dir: Path) -> str | None:
    """Set when there is no database file but there are backups: it was lost, not a first run."""
    try:
        if path.exists() or not any(backup_dir.glob("trading-*.sqlite.gz")):
            return None
    except OSError:
        return None
    return f"the file is missing, but there are backups of it in {backup_dir}"


def refuse_damaged(url: str) -> None:
    """Raise ``DatabaseDamagedError`` instead of letting anything write to a damaged file."""
    path = sqlite_file(url)
    damage = sqlite_damage(path) if path is not None else None
    if damage:
        raise DatabaseDamagedError(f"{path}: {damage}")


def running_problem(engine: Engine, url: str) -> tuple[str, bool] | None:
    """
    For an engine that already has the database open: ``(what is wrong, damaged)``,
    or None. Not damaged means unreachable for now, which can pass by itself.
    """
    path = sqlite_file(url)
    if path is not None:
        if not path.exists():
            return "the file is gone", True
        damage = sqlite_damage(path)
        if damage:
            return damage, True
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001 - whatever the driver raises, it can't be used
        return f"it cannot be reached ({type(exc).__name__})", False
    return None
