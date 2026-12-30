#!/usr/bin/env python3
"""
Backups for the trading database (trades, orders, balances, funding, audit log).

Standalone on purpose: only the standard library, plus `pg_dump`/`pg_restore`
on PATH for Postgres. It runs on the host, in the Docker image, or from a
systemd timer, and keeps working even if the trading_ai package is broken.

    python scripts/backup.py create            # one backup now, then prune
    python scripts/backup.py list
    python scripts/backup.py verify            # check the newest backup
    python scripts/backup.py restore FILE --yes
    python scripts/backup.py schedule --at 02:30   # loop forever (Docker sidecar)

SQLite backups use the online backup API, so they are consistent while the
engine keeps writing. Each backup is gzipped, written atomically, chmod 600,
and has a `.sha256` file next to it. Retention: the newest backup of each of
the last 7 days plus the newest of each of the last 4 ISO weeks.

Settings (flags win over environment):
    TRADING_AI_DATABASE_URL   default sqlite:///data/trading.db
    TRADING_AI_BACKUP_DIR     default data/backups
    TRADING_AI_BACKUP_DAILY   default 7
    TRADING_AI_BACKUP_WEEKLY  default 4
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import http.client
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

DEFAULT_DATABASE_URL = "sqlite:///data/trading.db"
DEFAULT_BACKUP_DIR = "data/backups"
PREFIX = "trading-"
STAMP_FORMAT = "%Y%m%dT%H%M%SZ"
NAME_RE = re.compile(r"^trading-(\d{8}T\d{6}Z)\.(sqlite\.gz|pgdump)$")


class BackupError(RuntimeError):
    """A backup or restore could not be completed safely."""


# ── Database URL handling ────────────────────────────────────


@dataclass(frozen=True)
class Target:
    kind: str  # "sqlite" | "postgres"
    path: Path | None = None  # sqlite file
    dsn: str | None = None  # libpq URL for pg_dump / pg_restore


def parse_database_url(url: str) -> Target:
    """Turn a SQLAlchemy URL into something sqlite3 or pg_dump understands."""
    scheme, _, rest = url.partition("://")
    backend = scheme.split("+", 1)[0].lower()
    if backend == "sqlite":
        # sqlite:///relative.db  -> "relative.db";  sqlite:////abs.db -> "/abs.db"
        path = rest[1:] if rest.startswith("/") else rest
        path = path.split("?", 1)[0]
        if not path or path == ":memory:":
            raise BackupError("An in-memory SQLite database can't be backed up.")
        return Target("sqlite", path=Path(path))
    if backend in ("postgresql", "postgres"):
        parts = urlsplit(url)
        # pg_dump wants plain postgresql://, not postgresql+psycopg://
        return Target("postgres", dsn=urlunsplit(("postgresql",) + tuple(parts)[1:]))
    raise BackupError(f"Unsupported database URL scheme: {scheme!r}")


def redact(dsn: str) -> str:
    parts = urlsplit(dsn)
    if parts.password:
        netloc = parts.netloc.replace(f":{parts.password}@", ":***@")
        return urlunsplit(parts._replace(netloc=netloc))
    return dsn


# ── Naming and retention ─────────────────────────────────────


def backup_name(kind: str, when: datetime) -> str:
    ext = "sqlite.gz" if kind == "sqlite" else "pgdump"
    return f"{PREFIX}{when.astimezone(UTC).strftime(STAMP_FORMAT)}.{ext}"


def parse_stamp(name: str) -> datetime | None:
    m = NAME_RE.match(name)
    if not m:
        return None
    return datetime.strptime(m.group(1), STAMP_FORMAT).replace(tzinfo=UTC)


def select_keep(names: Iterable[str], daily: int = 7, weekly: int = 4) -> set[str]:
    """
    Names to keep: the newest backup of each of the `daily` most recent days
    that have a backup, and the newest of each of the `weekly` most recent ISO
    weeks. Files that don't look like backups are never returned (and so are
    never touched by pruning, see `prune`).
    """
    dated = sorted(
        ((stamp, n) for n in names if (stamp := parse_stamp(n)) is not None),
        reverse=True,
    )
    keep: set[str] = set()
    days: set[object] = set()
    weeks: set[object] = set()
    for stamp, name in dated:
        day = stamp.date()
        week = stamp.isocalendar()[:2]
        if day not in days and len(days) < daily:
            days.add(day)
            keep.add(name)
        if week not in weeks and len(weeks) < weekly:
            weeks.add(week)
            keep.add(name)
    return keep


def list_backups(backup_dir: Path) -> list[Path]:
    if not backup_dir.is_dir():
        return []
    found = [p for p in backup_dir.iterdir() if p.is_file() and parse_stamp(p.name)]
    return sorted(found, key=lambda p: p.name)


def prune(backup_dir: Path, daily: int, weekly: int) -> list[Path]:
    backups = list_backups(backup_dir)
    keep = select_keep((p.name for p in backups), daily, weekly)
    removed = []
    for p in backups:
        if p.name not in keep:
            p.unlink()
            sidecar = p.with_name(p.name + ".sha256")
            if sidecar.exists():
                sidecar.unlink()
            removed.append(p)
    return removed


# ── Helpers ──────────────────────────────────────────────────


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_checksum(path: Path) -> None:
    sidecar = path.with_name(path.name + ".sha256")
    sidecar.write_text(f"{sha256_file(path)}  {path.name}\n", encoding="utf-8")
    os.chmod(sidecar, 0o600)


def check_checksum(path: Path) -> None:
    sidecar = path.with_name(path.name + ".sha256")
    if not sidecar.exists():
        raise BackupError(f"No checksum file for {path.name}; refusing to trust it.")
    expected = sidecar.read_text(encoding="utf-8").split()[0]
    if sha256_file(path) != expected:
        raise BackupError(f"Checksum mismatch for {path.name}: the file is damaged.")


def _read_only_uri(path: Path) -> str:
    # as_uri() gets Windows drive letters and characters like "#" or "?" right.
    return path.resolve().as_uri() + "?mode=ro"


def sqlite_integrity(path: Path) -> None:
    con = sqlite3.connect(_read_only_uri(path), uri=True)
    try:
        row = con.execute("PRAGMA integrity_check").fetchone()
    finally:
        con.close()
    if not row or row[0] != "ok":
        raise BackupError(f"SQLite integrity check failed for {path}: {row}")


def sqlite_summary(path: Path) -> dict[str, int]:
    """Row counts per table, for a quick human sanity check."""
    con = sqlite3.connect(_read_only_uri(path), uri=True)
    try:
        tables = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name")]
        return {t: con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}
    finally:
        con.close()


def _run(cmd: list[str]) -> None:
    exe = shutil.which(cmd[0])
    if exe is None:
        raise BackupError(f"{cmd[0]} is not installed (needed for Postgres backups).")
    result = subprocess.run([exe, *cmd[1:]], capture_output=True, text=True,
                            encoding="utf-8", errors="replace")
    if result.returncode != 0:
        raise BackupError(f"{cmd[0]} failed: {result.stderr.strip()}")


def _decompress_to(src: Path, dest: Path) -> None:
    with gzip.open(src, "rb") as fin, dest.open("wb") as fout:
        shutil.copyfileobj(fin, fout)


# ── Create ───────────────────────────────────────────────────


def create_backup(target: Target, backup_dir: Path, now: datetime | None = None) -> Path:
    now = now or datetime.now(UTC)
    backup_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(backup_dir, 0o700)
    final = backup_dir / backup_name(target.kind, now)
    if final.exists():
        raise BackupError(f"{final} already exists.")

    with tempfile.TemporaryDirectory(dir=backup_dir, prefix=".tmp-") as tmp:
        tmp_dir = Path(tmp)
        if target.kind == "sqlite":
            assert target.path is not None
            if not target.path.exists():
                raise BackupError(f"Database file {target.path} does not exist.")
            raw = tmp_dir / "snapshot.db"
            src = sqlite3.connect(_read_only_uri(target.path), uri=True)
            dst = sqlite3.connect(raw)
            try:
                src.backup(dst)  # consistent snapshot while the engine writes
            finally:
                dst.close()
                src.close()
            sqlite_integrity(raw)
            staged = tmp_dir / final.name
            with raw.open("rb") as fin, gzip.open(staged, "wb", compresslevel=6) as fout:
                shutil.copyfileobj(fin, fout)
        else:
            assert target.dsn is not None
            staged = tmp_dir / final.name
            _run(["pg_dump", "--format=custom", "--no-owner", "--no-privileges",
                  f"--file={staged}", target.dsn])
            _run(["pg_restore", "--list", str(staged)])  # proves the archive is readable
        os.chmod(staged, 0o600)
        os.replace(staged, final)  # atomic: no half-written backups
    write_checksum(final)
    return final


# ── Verify ───────────────────────────────────────────────────


def verify_backup(path: Path) -> dict[str, int] | None:
    """Checksum + full decompress + integrity check. Returns row counts for SQLite."""
    check_checksum(path)
    if path.name.endswith(".sqlite.gz"):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "verify.db"
            _decompress_to(path, db)
            sqlite_integrity(db)
            return sqlite_summary(db)
    _run(["pg_restore", "--list", str(path)])
    return None


# ── Restore ──────────────────────────────────────────────────


def api_is_up(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as r:
            return bool(r.status == 200)
    except (urllib.error.HTTPError, http.client.HTTPException):
        return True      # unhealthy, but something is running and has the database open
    except OSError:
        return False


def restore_backup(path: Path, target: Target, now: datetime | None = None) -> Path | None:
    """
    Restore `path` over the live database. For SQLite the current file is kept
    as `<db>.pre-restore-<stamp>` and its path is returned.
    """
    check_checksum(path)
    now = now or datetime.now(UTC)
    if target.kind == "sqlite":
        if not path.name.endswith(".sqlite.gz"):
            raise BackupError("That is a Postgres backup; the database URL is SQLite.")
        assert target.path is not None
        db = target.path
        db.parent.mkdir(parents=True, exist_ok=True)
        staged = db.with_name(f".{db.name}.restoring")
        _decompress_to(path, staged)
        try:
            sqlite_integrity(staged)
        except BackupError:
            staged.unlink(missing_ok=True)
            raise
        kept: Path | None = None
        if db.exists():
            kept = db.with_name(f"{db.name}.pre-restore-{now.strftime(STAMP_FORMAT)}")
            os.replace(db, kept)
        for suffix in ("-wal", "-shm", "-journal"):  # stale journals would corrupt it
            stale = db.with_name(db.name + suffix)
            if kept is not None and stale.exists():  # they can hold its newest trades
                os.replace(stale, kept.with_name(kept.name + suffix))
            stale.unlink(missing_ok=True)
        os.replace(staged, db)
        return kept
    if not path.name.endswith(".pgdump"):
        raise BackupError("That is a SQLite backup; the database URL is Postgres.")
    assert target.dsn is not None
    _run(["pg_restore", "--clean", "--if-exists", "--no-owner", "--no-privileges",
          "--single-transaction", f"--dbname={target.dsn}", str(path)])
    return None


# ── Schedule (Docker sidecar) ────────────────────────────────


def seconds_until(at: str, now: datetime) -> float:
    hh, mm = (int(x) for x in at.split(":"))
    nxt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if nxt <= now:
        nxt += timedelta(days=1)
    return (nxt - now).total_seconds()


def _log(msg: str, **fields: object) -> None:
    print(json.dumps({"ts": datetime.now(UTC).isoformat(timespec="seconds"),
                      "msg": msg, **fields}), flush=True)


def copy_latest(backup_dir: Path, copy_dir: Path, daily: int, weekly: int) -> Path:
    """Put the newest backup somewhere else (USB drive, synced folder) and check it."""
    latest = _resolve_backup("latest", backup_dir)
    check_checksum(latest)
    try:
        if copy_dir.resolve() == backup_dir.resolve():
            raise BackupError("The copy folder is the backup folder itself.")
        # The folder must exist: a missing drive must not become a folder on this disk.
        if not copy_dir.is_dir():
            raise BackupError(f"{copy_dir} is not there. Is the drive plugged in?")
        dest = copy_dir / latest.name
        partial = copy_dir / (latest.name + ".part")
        shutil.copyfile(latest, partial)
        os.replace(partial, dest)
        shutil.copyfile(latest.with_name(latest.name + ".sha256"),
                        dest.with_name(dest.name + ".sha256"))
        check_checksum(dest)
        prune(copy_dir, daily, weekly)
    except OSError as exc:
        raise BackupError(f"Could not copy the backup to {copy_dir}: {exc}") from exc
    return dest


def run_once(target: Target, backup_dir: Path, daily: int, weekly: int) -> Path:
    path = create_backup(target, backup_dir)
    removed = prune(backup_dir, daily, weekly)
    _log("backup created", file=str(path), bytes=path.stat().st_size,
         pruned=[p.name for p in removed])
    return path


# ── CLI ──────────────────────────────────────────────────────


def _resolve_backup(arg: str, backup_dir: Path) -> Path:
    if arg == "latest":
        backups = list_backups(backup_dir)
        if not backups:
            raise BackupError(f"No backups in {backup_dir}.")
        return backups[-1]
    p = Path(arg)
    if not p.exists() and (backup_dir / arg).exists():
        p = backup_dir / arg
    if not p.exists():
        raise BackupError(f"{arg} not found.")
    return p


def main(argv: list[str] | None = None) -> int:
    env = os.environ
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", default=env.get("TRADING_AI_DATABASE_URL") or DEFAULT_DATABASE_URL)
    parser.add_argument("--dir", default=env.get("TRADING_AI_BACKUP_DIR") or DEFAULT_BACKUP_DIR)
    parser.add_argument("--daily", type=int, default=int(env.get("TRADING_AI_BACKUP_DAILY", "7")))
    parser.add_argument("--weekly", type=int, default=int(env.get("TRADING_AI_BACKUP_WEEKLY", "4")))
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("create", help="take a backup now and prune old ones")
    sub.add_parser("copy", help="copy the newest backup to TRADING_AI_BACKUP_COPY_DIR")
    sub.add_parser("list", help="list backups, oldest first")
    v = sub.add_parser("verify", help="checksum + integrity-check a backup")
    v.add_argument("backup", nargs="?", default="latest")
    r = sub.add_parser("restore", help="restore a backup over the live database")
    r.add_argument("backup")
    r.add_argument("--yes", action="store_true", help="confirm you want to replace the data")
    r.add_argument("--force", action="store_true",
                   help="restore even though the engine's API answers (not recommended)")
    r.add_argument("--api-port", type=int, default=int(env.get("TRADING_API_PORT", "8765")))
    s = sub.add_parser("schedule", help="run forever, one backup a day (Docker sidecar)")
    s.add_argument("--at", default=env.get("TRADING_AI_BACKUP_AT", "02:30"),
                   help="UTC time of day, HH:MM")
    args = parser.parse_args(argv)

    backup_dir = Path(args.dir)
    try:
        target = parse_database_url(args.db)
        if args.cmd == "create":
            run_once(target, backup_dir, args.daily, args.weekly)
        elif args.cmd == "copy":
            where = env.get("TRADING_AI_BACKUP_COPY_DIR", "").strip()
            if where:
                dest = copy_latest(backup_dir, Path(where), args.daily, args.weekly)
                _log("backup copied", file=str(dest))
        elif args.cmd == "list":
            for p in list_backups(backup_dir):
                print(f"{p.name}  {p.stat().st_size:>12,} bytes")
        elif args.cmd == "verify":
            path = _resolve_backup(args.backup, backup_dir)
            counts = verify_backup(path)
            print(f"OK  {path.name}")
            for table, n in (counts or {}).items():
                print(f"    {table:<24} {n:>10,} rows")
        elif args.cmd == "restore":
            path = _resolve_backup(args.backup, backup_dir)
            if not args.yes:
                raise BackupError("Restoring replaces the live database. Re-run with --yes.")
            if api_is_up(args.api_port) and not args.force:
                raise BackupError("The engine is still running (its API answers on "
                                  f"port {args.api_port}). Stop it first.")
            kept = restore_backup(path, target)
            print(f"Restored {path.name}" + (f"; previous database kept at {kept}" if kept else ""))
        elif args.cmd == "schedule":
            seconds_until(args.at, datetime.now(UTC))  # validate HH:MM before looping
            _log("backup scheduler started", at_utc=args.at, dir=str(backup_dir),
                 db=redact(target.dsn) if target.dsn else str(target.path))
            while True:
                time.sleep(seconds_until(args.at, datetime.now(UTC)))
                try:
                    run_once(target, backup_dir, args.daily, args.weekly)
                except BackupError as exc:  # keep scheduling; the log shows the failure
                    _log("backup failed", error=str(exc))
    except BackupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
