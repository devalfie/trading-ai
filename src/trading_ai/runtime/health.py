"""
Host health for an unattended appliance: disk, memory, battery, clock, database
and backup age.

    python -m trading_ai.runtime.health            # text report
    python -m trading_ai.runtime.health --json

Exit code: 0 ok, 1 warning, 2 critical. A check that cannot be made (offline,
psutil missing, no database yet) is ``unknown``: shown, but never a failure.
Works without the engine, the API or any network service.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sqlite3
import struct
import sys
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.engine import make_url

try:
    import psutil
except ImportError:  # pragma: no cover - installed by deploy/windows/install.ps1
    psutil = None  # type: ignore[assignment]

OK, UNKNOWN, WARN, CRITICAL = "ok", "unknown", "warn", "critical"
_RANK = {OK: 0, UNKNOWN: 0, WARN: 1, CRITICAL: 2}

GIB = 1024 ** 3
NTP_SERVERS = ("time.windows.com", "pool.ntp.org")
_NTP_EPOCH_OFFSET = 2_208_988_800  # seconds from 1900 (NTP) to 1970 (Unix)


@dataclass(frozen=True)
class Thresholds:
    disk_warn_gib: float = 5.0
    disk_critical_gib: float = 1.0
    memory_warn_pct: float = 10.0       # available, as a share of total
    memory_critical_pct: float = 5.0
    battery_critical_pct: float = 20.0  # only while unplugged
    clock_warn_s: float = 5.0
    clock_critical_s: float = 60.0
    backup_warn_hours: float = 26.0
    backup_critical_hours: float = 72.0


@dataclass(frozen=True)
class Check:
    name: str
    status: str
    detail: str


@dataclass(frozen=True)
class Report:
    checked_at: str
    status: str
    checks: list[Check]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def worst(checks: list[Check]) -> str:
    return max((c.status for c in checks), key=_RANK.__getitem__, default=OK)


def check_disk(path: Path, t: Thresholds) -> Check:
    if psutil is None:
        return Check("disk", UNKNOWN, "psutil is not installed")
    probe = path.resolve()
    while not probe.is_dir():       # Windows refuses a file here
        probe = probe.parent
    free = psutil.disk_usage(str(probe)).free / GIB
    status = CRITICAL if free < t.disk_critical_gib else WARN if free < t.disk_warn_gib else OK
    return Check("disk", status, f"{free:.1f} GiB free")


def check_memory(t: Thresholds) -> Check:
    if psutil is None:
        return Check("memory", UNKNOWN, "psutil is not installed")
    mem = psutil.virtual_memory()
    pct = 100.0 * mem.available / mem.total
    status = (CRITICAL if pct < t.memory_critical_pct
              else WARN if pct < t.memory_warn_pct else OK)
    return Check("memory", status, f"{pct:.0f}% available")


def check_battery(t: Thresholds) -> Check:
    if psutil is None:
        return Check("battery", UNKNOWN, "psutil is not installed")
    reader = getattr(psutil, "sensors_battery", None)
    battery = reader() if reader else None
    if battery is None:
        return Check("battery", OK, "no battery")
    if battery.power_plugged:
        return Check("battery", OK, f"on mains power, {battery.percent:.0f}%")
    status = CRITICAL if battery.percent < t.battery_critical_pct else WARN
    return Check("battery", status, f"running on battery, {battery.percent:.0f}% left")


def ntp_offset(server: str, timeout: float = 3.0) -> float:
    """Seconds the local clock is behind (+) or ahead of (-) ``server`` (SNTP)."""
    packet = b"\x1b" + 47 * b"\0"  # LI 0, version 3, client mode
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        sent = time.time()
        sock.sendto(packet, (server, 123))
        data, _ = sock.recvfrom(48)
        received = time.time()
    if len(data) < 48:
        raise OSError("short NTP reply")
    seconds, fraction = struct.unpack("!II", data[40:48])  # server transmit time
    if seconds == 0:
        raise OSError("NTP server refused the request")
    server_time = seconds - _NTP_EPOCH_OFFSET + fraction / 2 ** 32
    return server_time - (sent + received) / 2


def check_clock(t: Thresholds, offset: Callable[[str], float] = ntp_offset) -> Check:
    for server in NTP_SERVERS:
        try:
            drift = offset(server)
        except OSError:
            continue
        status = (CRITICAL if abs(drift) > t.clock_critical_s
                  else WARN if abs(drift) > t.clock_warn_s else OK)
        return Check("clock", status, f"off by {drift:+.1f} s against {server}")
    return Check("clock", UNKNOWN, "no time server reachable")


def sqlite_path(database_url: str) -> Path | None:
    url = make_url(database_url)
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        return None
    return Path(url.database)


def check_database(database_url: str) -> Check:
    db = sqlite_path(database_url)
    if db is None:
        return Check("database", UNKNOWN, "not a local SQLite file")
    if not db.exists():
        return Check("database", UNKNOWN, "not created yet")
    try:
        uri = db.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=30)) as con:
            row = con.execute("PRAGMA quick_check").fetchone()
    except sqlite3.Error as exc:
        return Check("database", CRITICAL, f"cannot be read: {exc}")
    if not row or row[0] != "ok":
        return Check("database", CRITICAL, "failed the integrity check")
    return Check("database", OK, "integrity ok")


def newest_backup_age_hours(backup_dir: Path, now: float | None = None) -> float | None:
    if not backup_dir.is_dir():
        return None
    times = [p.stat().st_mtime for p in backup_dir.glob("trading-*")
             if p.name.endswith((".sqlite.gz", ".pgdump"))]
    if not times:
        return None
    return ((time.time() if now is None else now) - max(times)) / 3600


def check_backup(backup_dir: Path, t: Thresholds) -> Check:
    age = newest_backup_age_hours(backup_dir)
    if age is None:
        return Check("backup", WARN, "no backup yet")
    status = (CRITICAL if age > t.backup_critical_hours
              else WARN if age > t.backup_warn_hours else OK)
    return Check("backup", status, f"newest is {age:.1f} h old")


def collect(database_url: str | None = None, backup_dir: Path | str | None = None,
            thresholds: Thresholds | None = None,
            offset: Callable[[str], float] = ntp_offset) -> Report:
    """Run every check. One that raises is reported as ``unknown``, never fatal."""
    from trading_ai.storage.store import resolve_database_url

    t = thresholds or Thresholds()
    url = resolve_database_url(database_url)
    backups = Path(backup_dir or os.environ.get("TRADING_AI_BACKUP_DIR") or "data/backups")
    steps: list[tuple[str, Callable[[], Check]]] = [
        ("disk", lambda: check_disk(sqlite_path(url) or Path("."), t)),
        ("memory", lambda: check_memory(t)),
        ("battery", lambda: check_battery(t)),
        ("clock", lambda: check_clock(t, offset)),
        ("database", lambda: check_database(url)),
        ("backup", lambda: check_backup(backups, t)),
    ]
    checks = []
    for name, step in steps:
        try:
            checks.append(step())
        except Exception as exc:  # noqa: BLE001 - a broken sensor must not stop the rest
            checks.append(Check(name, UNKNOWN, f"check failed: {type(exc).__name__}"))
    try:
        from trading_ai.observability.ledger_health import checks as ledger_checks

        checks += ledger_checks(url)
    except Exception as exc:  # noqa: BLE001
        checks.append(Check("trading", UNKNOWN, f"check failed: {type(exc).__name__}"))
    return Report(datetime.now(UTC).isoformat(timespec="seconds"), worst(checks), checks)


def write_report(report: Report, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(report.to_dict(), indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Appliance health report.")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    from trading_ai.settings import load_env_file

    load_env_file(".env")
    report = collect()
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        for c in report.checks:
            print(f"{c.status.upper():<8} {c.name:<9} {c.detail}")
        print(f"overall: {report.status}")
    return _RANK[report.status]


if __name__ == "__main__":
    sys.exit(main())
