#!/usr/bin/env python3
"""
Monthly disaster-recovery drill: prove last night's backup can be restored.

    python scripts/dr_drill.py run                  # drill the newest backup now
    python scripts/dr_drill.py run --backup FILE    # drill a specific backup
    python scripts/dr_drill.py schedule --day 1 --at 03:30   # loop (Docker sidecar)
    trading-ai db drill                             # same as `run`

What one drill does, without touching the live database:
  1. picks the newest backup in TRADING_AI_BACKUP_DIR and checks its age
     (default: at most 26 hours, i.e. last night's 02:30 backup);
  2. verifies its checksum and archive (scripts/backup.py verify);
  3. restores it into a scratch copy: a temp SQLite file, or a temporary
     Postgres database `trading_ai_drill_<stamp>` that is dropped afterwards;
  4. opens the copy with this version of trading-ai (so pending schema
     migrations run on real data first) and checks the invariants in
     trading_ai.observability.dbcheck: hash chains, ledger balance, order ids,
     fills;
  5. compares append-only tables with the live database: the backup must never
     hold more orders, fills or audit rows than live does;
  6. writes the result to <backup dir>/drills/drill-<stamp>.json and
     drills/last.json (read by /metrics), and sends a one-line ntfy alert:
     low priority on success, high on failure.
Exit code 0 when every step passed, 1 otherwise.

Settings (flags win): TRADING_AI_DATABASE_URL, TRADING_AI_BACKUP_DIR,
TRADING_AI_DRILL_MAX_AGE_HOURS (26), TRADING_AI_DRILL_SCRATCH_URL (Postgres
server for the scratch database; default: the live server, which needs the
CREATEDB privilege), TRADING_NOTIFY_NTFY_* for the alert.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

DEFAULT_MAX_AGE_HOURS = 26.0
# Tables that only ever grow (retention keeps them forever): a backup holding
# more rows than live means it came from another database, or live lost data.
APPEND_ONLY = ("orders", "fills", "trades", "audit_log", "funding_ledger", "funding_transfers",
               "income")


def load_backup_module() -> ModuleType:
    """scripts/backup.py, loaded from next to this file (works in Docker and a checkout)."""
    name = "trading_ai_backup_script"
    if name in sys.modules:
        return sys.modules[name]
    path = Path(__file__).with_name("backup.py")
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


bk = load_backup_module()


@dataclass
class Step:
    name: str
    ok: bool
    detail: str = ""


@dataclass
class DrillResult:
    started_at: str
    finished_at: str = ""
    finished_at_unix: float = 0.0
    backup: str | None = None
    backup_age_seconds: float | None = None
    restore_seconds: float | None = None
    newest_record_at: str | None = None
    steps: list[Step] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return bool(self.steps) and all(s.ok for s in self.steps)

    def add(self, name: str, ok: bool, detail: str = "") -> bool:
        self.steps.append(Step(name, ok, detail))
        return ok

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["ok"] = self.ok
        return d

    def summary(self) -> str:
        passed = sum(s.ok for s in self.steps)
        if self.ok:
            age = (self.backup_age_seconds or 0) / 3600
            return (f"Restored {self.backup} ({age:.1f} h old) in "
                    f"{self.restore_seconds or 0:.1f} s; {passed}/{len(self.steps)} checks OK.")
        failed = "; ".join(f"{s.name}: {s.detail}" for s in self.steps if not s.ok)
        return f"{len(self.steps) - passed} of {len(self.steps)} checks failed. {failed}"[:900]


# ── scratch databases ────────────────────────────────────────


def _pg_url(url: str) -> Any:
    from sqlalchemy.engine import make_url
    u = make_url(url)
    if u.get_backend_name() != "postgresql":
        raise bk.BackupError("A Postgres backup needs a Postgres server for the scratch copy: "
                             "set TRADING_AI_DRILL_SCRATCH_URL.")
    if u.drivername == "postgresql":
        u = u.set(drivername="postgresql+psycopg")
    return u


class Scratch:
    """A throwaway database to restore into. Use as a context manager."""

    def __init__(self, kind: str, server_url: str | None, stamp: str) -> None:
        self.kind = kind
        self.server_url = server_url
        self.name = f"trading_ai_drill_{stamp.lower()}_{uuid.uuid4().hex[:6]}"
        self._tmp: tempfile.TemporaryDirectory[str] | None = None
        self.url = ""
        self.target: Any = None

    def __enter__(self) -> Scratch:
        if self.kind == "sqlite":
            self._tmp = tempfile.TemporaryDirectory(prefix="trading-ai-drill-")
            path = Path(self._tmp.name) / "drill.db"
            self.url = f"sqlite:///{path}"
            self.target = bk.Target("sqlite", path=path)
            return self
        from sqlalchemy import create_engine, text
        server = _pg_url(self.server_url or "")
        admin = create_engine(server, isolation_level="AUTOCOMMIT")
        try:
            with admin.connect() as conn:
                conn.execute(text(f'CREATE DATABASE "{self.name}"'))
        finally:
            admin.dispose()
        url = server.set(database=self.name)
        self.url = url.render_as_string(hide_password=False)
        libpq = url.set(drivername="postgresql").render_as_string(hide_password=False)
        self.target = bk.Target("postgres", dsn=libpq)
        return self

    def __exit__(self, *exc: object) -> None:
        if self._tmp is not None:
            self._tmp.cleanup()
            return
        from sqlalchemy import create_engine, text
        admin = create_engine(_pg_url(self.server_url or ""), isolation_level="AUTOCOMMIT")
        try:
            with admin.connect() as conn:
                conn.execute(text(f'DROP DATABASE IF EXISTS "{self.name}" WITH (FORCE)'))
        except Exception as e:  # noqa: BLE001 - report, never mask the drill result
            print(f"warning: could not drop scratch database {self.name}: {e}", file=sys.stderr)
        finally:
            admin.dispose()


# ── the drill ────────────────────────────────────────────────


def _live_counts(db_url: str) -> dict[str, int] | None:
    """Row counts of append-only tables in the live database; None if unreachable.

    Strictly read-only: SQLite is opened with mode=ro, so a missing live file
    is reported as unreachable instead of being created empty.
    """
    from sqlalchemy import create_engine, func, inspect, select, table
    try:
        target = bk.parse_database_url(db_url)
        if target.kind == "sqlite":
            if not target.path.exists():
                return None
            url = f"sqlite:///file:{target.path.resolve()}?mode=ro&uri=true"
        else:
            url = db_url
        eng = create_engine(url)
        try:
            with eng.connect() as conn:
                present = set(inspect(conn).get_table_names())
                return {t: int(conn.execute(select(func.count()).select_from(table(t)))
                               .scalar_one()) for t in APPEND_ONLY if t in present}
        finally:
            eng.dispose()
    except Exception:  # noqa: BLE001
        return None


def run_drill(db_url: str, backup_dir: Path, *, backup: str | None = None,
              max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
              scratch_url: str | None = None,
              now: datetime | None = None) -> DrillResult:
    now = now or datetime.now(UTC)
    result = DrillResult(started_at=now.isoformat(timespec="seconds"))
    try:
        _drill(result, db_url, backup_dir, backup, max_age_hours, scratch_url, now)
    except Exception as exc:  # noqa: BLE001 - any crash is a failed drill, never silent
        result.add("drill", False, f"{type(exc).__name__}: {exc}")
    end = datetime.now(UTC)
    result.finished_at = end.isoformat(timespec="seconds")
    result.finished_at_unix = end.timestamp()
    return result


def _drill(result: DrillResult, db_url: str, backup_dir: Path, backup: str | None,
           max_age_hours: float, scratch_url: str | None, now: datetime) -> None:
    # 1. pick the backup and check its age
    try:
        path = bk._resolve_backup(backup or "latest", backup_dir)
    except bk.BackupError as exc:
        result.add("backup found", False, str(exc))
        return
    result.backup = path.name
    stamp = bk.parse_stamp(path.name)
    if stamp is None:
        result.add("backup found", False, f"{path.name} is not a trading-ai backup name")
        return
    age = (now - stamp).total_seconds()
    result.backup_age_seconds = round(age, 1)
    result.add("backup fresh", age <= max_age_hours * 3600,
               f"{age / 3600:.1f} h old (limit {max_age_hours:g} h)")

    # 2. checksum + archive readable
    try:
        bk.verify_backup(path)
        result.add("backup verified", True, "checksum and archive OK")
    except bk.BackupError as exc:
        result.add("backup verified", False, str(exc))
        return

    # 3. restore into scratch, 4. open with this code and check invariants
    kind = "sqlite" if path.name.endswith(".sqlite.gz") else "postgres"
    with Scratch(kind, scratch_url or (db_url if kind == "postgres" else None),
                 stamp.strftime(bk.STAMP_FORMAT)) as scratch:
        t0 = time.perf_counter()
        bk.restore_backup(path, scratch.target)
        from trading_ai.observability.dbcheck import check_database
        from trading_ai.storage import TradingStore
        store = TradingStore(scratch.url)   # runs pending migrations on the copy
        result.restore_seconds = round(time.perf_counter() - t0, 3)
        result.add("restored and opened", True,
                   f"{kind} restore + migrations in {result.restore_seconds:.2f} s")
        try:
            report = check_database(store.engine)
        finally:
            store.dispose()
    for c in report.checks:
        result.add(c.name, c.ok, c.detail)
    result.counts = report.counts
    if report.newest_record_at is not None:
        result.newest_record_at = report.newest_record_at.isoformat(timespec="seconds")

    # 5. backup must not be ahead of live on append-only tables
    live = _live_counts(db_url)
    if live is None:
        result.add("not ahead of live", True, "live database not reachable; skipped")
    else:
        ahead = {t: (report.counts.get(t, 0), n) for t, n in live.items()
                 if report.counts.get(t, 0) > n}
        result.add("not ahead of live", not ahead,
                   "; ".join(f"{t}: backup {b} rows, live {n}" for t, (b, n) in ahead.items())
                   or "append-only tables consistent with live")


# ── output ───────────────────────────────────────────────────


def write_result(result: DrillResult, backup_dir: Path) -> Path:
    out = backup_dir / "drills"
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromtimestamp(result.finished_at_unix or time.time(), UTC)
    body = json.dumps(result.to_dict(), indent=2, default=str) + "\n"
    path = out / f"drill-{stamp.strftime(bk.STAMP_FORMAT)}.json"
    for p in (path, out / "last.json"):
        tmp = p.with_name(f".{p.name}.tmp")
        tmp.write_text(body, encoding="utf-8")
        os.replace(tmp, p)   # atomic: /metrics never reads half a file
    return path


def notify(result: DrillResult, send: Callable[[Any], bool] | None = None) -> bool:
    """One ntfy line. Returns False when alerts aren't configured or delivery failed."""
    from trading_ai.notify.base import Alert
    if send is None:
        from trading_ai.notify.ntfy import NtfyNotifier
        notifier = NtfyNotifier.from_env()
        if notifier is None:
            return False
        send = notifier.send
    alert = Alert(
        title="DR drill passed" if result.ok else "DR drill FAILED",
        message=result.summary(),
        priority="low" if result.ok else "high",
        tags=("white_check_mark",) if result.ok else ("rotating_light",),
        kind="dr_drill")
    return bool(send(alert))


def print_result(result: DrillResult) -> None:
    for s in result.steps:
        print(f"{'PASS' if s.ok else 'FAIL'}  {s.name:<22} {s.detail}")
    print(("OK    " if result.ok else "FAILED ") + result.summary())


# ── CLI ──────────────────────────────────────────────────────


def seconds_until_monthly(day: int, at: str, now: datetime) -> float:
    """Seconds until the next `day` of a month at `at` (UTC HH:MM). Day 1-28."""
    if not 1 <= day <= 28:
        raise ValueError("--day must be 1-28 so it exists in every month")
    hh, mm = (int(x) for x in at.split(":"))
    nxt = now.replace(day=day, hour=hh, minute=mm, second=0, microsecond=0)
    if nxt <= now:
        nxt = (nxt.replace(day=1) + timedelta(days=32)).replace(day=day)
    return (nxt - now).total_seconds()


def drill_once(args: argparse.Namespace) -> int:
    backup_dir = Path(args.dir)
    result = run_drill(args.db, backup_dir, backup=getattr(args, "backup", None),
                       max_age_hours=args.max_age_hours, scratch_url=args.scratch_url)
    path = write_result(result, backup_dir)
    print_result(result)
    print(f"result: {path}")
    if not args.no_notify:
        notify(result)
    return 0 if result.ok else 1


def build_parser() -> argparse.ArgumentParser:
    env = os.environ
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    p.add_argument("--db", default=env.get("TRADING_AI_DATABASE_URL") or bk.DEFAULT_DATABASE_URL)
    p.add_argument("--dir", default=env.get("TRADING_AI_BACKUP_DIR") or bk.DEFAULT_BACKUP_DIR)
    p.add_argument("--max-age-hours", type=float,
                   default=float(env.get("TRADING_AI_DRILL_MAX_AGE_HOURS", DEFAULT_MAX_AGE_HOURS)))
    p.add_argument("--scratch-url", default=env.get("TRADING_AI_DRILL_SCRATCH_URL") or None,
                   help="Postgres server URL for the scratch database")
    p.add_argument("--no-notify", action="store_true", help="don't send the ntfy alert")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run one drill now")
    r.add_argument("--backup", default=None, help="backup file (default: newest)")
    s = sub.add_parser("schedule", help="run forever, one drill a month (Docker sidecar)")
    s.add_argument("--day", type=int, default=int(env.get("TRADING_AI_DRILL_DAY", "1")))
    s.add_argument("--at", default=env.get("TRADING_AI_DRILL_AT", "03:30"),
                   help="UTC time, after the nightly backup")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "run":
        return drill_once(args)
    seconds_until_monthly(args.day, args.at, datetime.now(UTC))   # validate first
    print(json.dumps({"msg": "DR drill scheduler started", "day": args.day, "at_utc": args.at}),
          flush=True)
    while True:
        time.sleep(seconds_until_monthly(args.day, args.at, datetime.now(UTC)))
        drill_once(args)


if __name__ == "__main__":
    sys.exit(main())
