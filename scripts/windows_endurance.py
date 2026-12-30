"""
Endurance run of the installed Windows appliance: break it, and check it heals.

    python scripts/windows_endurance.py --hours 0          # every scenario once
    python scripts/windows_endurance.py --hours 3          # then keep breaking it

Run it on a throwaway machine (the GitHub Actions runner), as an administrator,
after ``deploy/windows/bootstrap.ps1``. It kills and hangs processes, blocks the
engine's network with a firewall rule, edits ``.env`` and replaces the git
remote with a local copy. Never run it on the laptop that trades.

After every disruption it checks that the engine answers again, that exactly
one supervisor and one engine are running, and that no stored record is gone.
Phone alerts go to a stand-in ntfy server on this machine and are read back.

It cannot show what a hosted machine does not have: sleep, the lid, the
battery, Wi-Fi, or starting again after a reboot.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import random
import re
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import psutil

ROOT = Path(__file__).resolve().parents[1]
WINDOWS = ROOT / "deploy" / "windows"
TASK = "TradingAI"
RULE = "trading-ai-endurance"
API_PORT = 8765
NTFY_PORT = 9099
TOPIC = "endurance-run-topic-0123456789"
DB = ROOT / "data" / "trading.db"
LOG = ROOT / "logs" / "appliance.log"
# Tables that only ever grow. In the first three a stored row never changes.
FROZEN = ("audit_log", "events", "fills")
GROWING = (*FROZEN, "runs", "orders", "trades", "balance_snapshots")


class CheckError(AssertionError):
    """A check did not hold."""


def check(condition: object, message: str) -> None:
    if not condition:
        raise CheckError(message)


def say(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


# ── the stand-in phone alert server ─────────────────────────


class Alerts:
    """Records what would have reached the phone."""

    def __init__(self) -> None:
        self.received: list[tuple[float, str, str]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                with contextlib.suppress(ValueError):
                    row = json.loads(body)
                    outer.received.append(
                        (time.time(), str(row.get("title")), str(row.get("message"))))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", NTFY_PORT), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def since(self, start: float, words: str) -> list[str]:
        return [title for at, title, message in self.received
                if at >= start and words.lower() in f"{title} {message}".lower()]

    def wait(self, start: float, words: str, timeout: float) -> None:
        until(lambda: self.since(start, words), timeout, f"no phone alert with {words!r}")


# ── looking at the machine ──────────────────────────────────


def until(condition: Callable[[], object], timeout: float, message: str,
          every: float = 2.0) -> float:
    start = time.monotonic()
    while True:
        if condition():
            return time.monotonic() - start
        if time.monotonic() - start > timeout:
            raise CheckError(f"{message} (waited {timeout:.0f} s)")
        time.sleep(every)


def processes(script: str) -> list[list[psutil.Process]]:
    """The running copies of ``script``. A venv launcher and the interpreter it
    starts have the same command line and count as one copy."""
    found: dict[int, psutil.Process] = {}
    for proc in psutil.process_iter(["cmdline"]):
        cmdline = proc.info["cmdline"] or []
        if any(Path(part).name == script for part in cmdline[1:3]):
            found[proc.pid] = proc
    copies: dict[int, list[psutil.Process]] = {}
    for proc in found.values():
        top = proc
        with contextlib.suppress(psutil.Error):
            while top.ppid() in found:
                top = found[top.ppid()]
        copies.setdefault(top.pid, []).append(proc)
    return list(copies.values())


def supervisors() -> list[list[psutil.Process]]:
    return processes("supervisor.py")


def engines() -> list[list[psutil.Process]]:
    return processes("engine_entry.py")


def healthy() -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{API_PORT}/healthz", timeout=5) as resp:
            return bool(resp.status == 200)
    except OSError:
        return False


def kill(copies: list[list[psutil.Process]]) -> None:
    for procs in copies:
        for proc in procs:
            with contextlib.suppress(psutil.Error):
                proc.kill()


def log_text() -> str:
    return LOG.read_text(encoding="utf-8", errors="replace") if LOG.exists() else ""


# ── records ─────────────────────────────────────────────────


Records = dict[str, dict[int, str]]


def records() -> Records:
    """Every row of the tables that only grow: rowid to a fingerprint."""
    out: Records = {}
    with contextlib.closing(sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)) as db:
        have = {name for (name,) in db.execute("SELECT name FROM sqlite_master")}
        for table in GROWING:
            if table not in have:
                continue
            rows = db.execute(f"SELECT rowid, * FROM {table}")  # noqa: S608 - fixed names
            out[table] = {row[0]: hashlib.sha256(repr(row[1:]).encode()).hexdigest()
                          if table in FROZEN else "" for row in rows}
    return out


def lost(before: Records, after: Records) -> list[str]:
    """What is gone or was rewritten since ``before``."""
    problems = []
    for table, rows in before.items():
        now = after.get(table, {})
        gone = [i for i in rows if i not in now]
        changed = [i for i, mark in rows.items() if i in now and now[i] != mark]
        if gone:
            problems.append(f"{table}: {len(gone)} rows gone")
        if changed:
            problems.append(f"{table}: {len(changed)} rows rewritten")
    return problems


# ── driving the appliance ───────────────────────────────────


def run(*command: str, timeout: float = 900, cwd: Path = ROOT) -> tuple[int, str]:
    result = subprocess.run(command, cwd=cwd, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=timeout)
    return result.returncode, (result.stdout + result.stderr).strip()


def powershell(script: str, *args: str) -> tuple[int, str]:
    return run("powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
               "-File", str(WINDOWS / script), *args)


def ps(command: str) -> tuple[int, str]:
    return run("powershell", "-NoProfile", "-Command", command)


def venv_python() -> str:
    return str(ROOT / ".venv" / "Scripts" / "python.exe")


class Endurance:
    def __init__(self, data_provider: str) -> None:
        self.provider = data_provider
        self.alerts = Alerts()
        self.results: list[tuple[str, str, str]] = []
        self.known: Records = {}
        self.samples: list[tuple[float, float, int]] = []   # minutes, MB, handles
        self.began = time.monotonic()

    # ── shared checks ───────────────────────────────────────

    def up(self, timeout: float) -> float:
        """Wait until one supervisor and one engine run and the engine answers."""
        return until(lambda: healthy() and len(engines()) == 1 and len(supervisors()) == 1,
                     timeout, f"not back: healthy={healthy()}, engines={len(engines())}, "
                              f"supervisors={len(supervisors())}")

    def invariants(self) -> None:
        check(len(supervisors()) == 1, f"{len(supervisors())} supervisors running")
        check(len(engines()) == 1, f"{len(engines())} engines running")
        now = records()
        problems = lost(self.known, now)
        check(not problems, "records lost: " + "; ".join(problems))
        self.known = now

    def sample(self) -> None:
        total, handles = 0.0, 0
        for procs in [*engines(), *supervisors()]:
            for proc in procs:
                with contextlib.suppress(psutil.Error):
                    total += proc.memory_info().rss / 1e6
                    if hasattr(proc, "num_handles"):
                        handles += proc.num_handles()
        self.samples.append(((time.monotonic() - self.began) / 60, total, handles))

    def scenario(self, name: str, body: Callable[[], str]) -> None:
        say(f"=== {name}")
        try:
            detail = body()
            self.invariants()
            outcome = "PASS"
        except Exception as exc:  # noqa: BLE001 - report it and carry on
            outcome, detail = "FAIL", str(exc) if isinstance(exc, CheckError) else (
                traceback.format_exc()[-1500:])
            say("Last lines of the appliance log:\n" + "\n".join(log_text().splitlines()[-25:]))
            self.recover()
        say(f"{outcome}  {name}: {detail}")
        self.results.append((name, outcome, detail))
        self.sample()

    def recover(self) -> None:
        """After a failure, get back to a running appliance for the next test."""
        self.unblock()
        with contextlib.suppress(Exception):
            powershell("stop.ps1")
            kill(supervisors())
            kill(engines())
            powershell("start.ps1")
            self.up(600)
            self.known = records()

    def restart(self) -> None:
        code, out = powershell("stop.ps1")
        check(code == 0, f"stop.ps1 failed: {out[-400:]}")
        until(lambda: not engines() and not supervisors(), 120, "still running after stop.ps1")
        code, out = powershell("start.ps1")
        check(code == 0, f"start.ps1 failed: {out[-400:]}")
        self.up(300)

    # ── scenarios ───────────────────────────────────────────

    def fresh_install(self) -> str:
        """As the one-line setup left it: no keys, no settings of our own."""
        self.up(300)
        code, out = powershell("check.ps1")
        print(out, flush=True)
        problems = [line.strip() for line in out.splitlines()
                    if line.strip().startswith("PROBLEM")]
        check(not problems, f"check.ps1 on a fresh install: {problems}")
        listen = [c for c in psutil.net_connections("tcp")
                  if c.status == psutil.CONN_LISTEN and c.laddr.port in (API_PORT, 8050)]
        check(len(listen) >= 2 and all(c.laddr.ip == "127.0.0.1" for c in listen),
              f"ports not loopback only: {[tuple(c.laddr) for c in listen]}")
        _, xml = ps(f"Export-ScheduledTask -TaskName {TASK}")
        check("BootTrigger" in xml and "S4U" in xml,
              "the task would not start at boot without a logon")
        return "engine up with no keys; check.ps1 reports no problem"

    def configure(self) -> str:
        """Turn on alerts (to the stand-in) and crypto bars, which trade all night."""
        values = {"TRADING_NOTIFY_NTFY_URL": f"http://127.0.0.1:{NTFY_PORT}",
                  "TRADING_NOTIFY_NTFY_TOPIC": TOPIC,
                  "TRADING_AI_SYMBOLS": "BTC-USD,ETH-USD",
                  "TRADING_AI_TIMEFRAME": "15m"}
        if self.provider != "yfinance":
            values["TRADING_AI_DATA_PROVIDER"] = self.provider
        # Added at the end: for a name set twice, the engine's loader takes the last.
        env_file = ROOT / ".env"
        kept = [line for line in env_file.read_text(encoding="utf-8-sig").splitlines()
                if line.split("=")[0].strip() not in values]
        env_file.write_text("\n".join(kept + [f"{k}={v}" for k, v in values.items()]) + "\n",
                            encoding="utf-8")
        self.restart()
        self.known = records()
        return f"symbols BTC-USD and ETH-USD on 15m bars; alerts go to port {NTFY_PORT}"

    def engine_killed(self) -> str:
        kill(engines())
        took = until(lambda: not healthy(), 30, "still answering after the kill")
        took += self.up(240)
        return f"back after {took:.0f} s"

    def engine_keeps_dying(self) -> str:
        start = time.time()
        for _ in range(3):
            until(lambda: len(engines()) == 1, 400, "no engine to kill")
            time.sleep(3)
            kill(engines())
            until(lambda: not engines(), 30, "engine did not die")
        self.alerts.wait(start, "keeps stopping", 120)
        took = self.up(600)
        return f"alert arrived; back after {took:.0f} s"

    def engine_hung(self) -> str:
        self.up(300)
        time.sleep(30)          # one good probe, so the start-up grace is over
        start = time.time()
        frozen = [p for procs in engines() for p in procs]
        for proc in frozen:
            proc.suspend()
        try:
            until(lambda: not any(p.is_running() and p.status() != psutil.STATUS_ZOMBIE
                                  for p in frozen), 600, "the hung engine was not killed")
        finally:
            for proc in frozen:
                with contextlib.suppress(psutil.Error):
                    proc.resume()
        took = time.time() - start
        self.alerts.wait(start, "hung", 60)
        self.up(300)
        return f"killed after {took:.0f} s, alert arrived, engine back"

    def supervisor_killed(self) -> str:
        start = time.time()
        old = {p.pid for procs in supervisors() for p in procs}
        kill(supervisors())
        took = until(lambda: any(p.pid not in old for procs in supervisors() for p in procs),
                     420, "Task Scheduler did not restart the supervisor")
        self.up(300)
        self.alerts.wait(start, "unexpected", 420)
        return f"restarted by Task Scheduler after {took:.0f} s; alert arrived"

    def everything_killed(self) -> str:
        """As near to a power cut as a running machine gets."""
        start = time.time()
        kill(supervisors())
        kill(engines())
        took = self.up(600)
        self.alerts.wait(start, "unexpected", 420)
        return f"back after {took:.0f} s; alert arrived"

    def started_twice(self) -> str:
        first = {p.pid for procs in [*supervisors(), *engines()] for p in procs}
        powershell("start.ps1")
        ps(f"Start-ScheduledTask -TaskName {TASK}")
        code, out = run(venv_python(), str(WINDOWS / "supervisor.py"), timeout=120)
        check(code == 0, f"a second supervisor exited {code}: {out[-400:]}")
        code, out = run(venv_python(), "-c", "from trading_ai.main import cli; cli()", "run",
                        "--symbols", "BTC-USD", "--timeframe", "15m", "--paper",
                        "--paper-book", "main", timeout=180)
        check(code == 75, f"a second engine on the same account exited {code}, not 75: "
                          f"{out[-600:]}")
        now = {p.pid for procs in [*supervisors(), *engines()] for p in procs}
        check(first == now, "the running supervisor or engine was replaced")
        return "second supervisor stood aside; second engine refused the account"

    def stop_stays_stopped(self) -> str:
        code, out = powershell("stop.ps1")
        check(code == 0, f"stop.ps1 failed: {out[-400:]}")
        until(lambda: not engines() and not supervisors(), 120, "still running after stop.ps1")
        check("Engine stopped (exit 0)" in log_text(), "the engine did not shut down cleanly")
        for _ in range(39):     # longer than the 5-minute watchdog
            time.sleep(10)
            check(not engines() and not supervisors(), "it started again by itself")
        code, out = powershell("start.ps1")
        check(code == 0, f"start.ps1 failed: {out[-400:]}")
        return f"stayed stopped for 6.5 min; back {self.up(300):.0f} s after start.ps1"

    # ── network ─────────────────────────────────────────────

    def block(self) -> None:
        """Cut the appliance off. Loopback (the API, the alert stand-in) stays."""
        _, exe = run(venv_python(), "-c", "import sys; print(sys._base_executable)")
        ps("Set-NetFirewallProfile -All -Enabled True")
        for program in (exe.strip(), venv_python()):
            code, out = ps(f"New-NetFirewallRule -DisplayName {RULE} -Direction Outbound "
                           f"-Action Block -Program '{program}' | Out-Null")
            check(code == 0, f"could not add the firewall rule: {out}")
        code, _ = run(venv_python(), "-c",
                      "import socket; socket.create_connection(('1.1.1.1', 443), 10)")
        check(code != 0, "the firewall rule does not block anything")

    def unblock(self) -> None:
        if sys.platform == "win32":
            ps(f"Remove-NetFirewallRule -DisplayName {RULE} -ErrorAction SilentlyContinue")

    def network_cut(self, minutes: float) -> str:
        cycles_before = self.data_outages()
        start = time.time()
        self.block()
        try:
            end = time.monotonic() + minutes * 60
            while time.monotonic() < end:
                check(healthy(), "the engine stopped answering without a network")
                time.sleep(20)
                self.sample()
            self.invariants()
        finally:
            self.unblock()
        detail = f"engine kept answering for {minutes:.0f} min offline"
        if self.provider != "synthetic" and minutes >= 33:
            check(self.data_outages() > cycles_before,
                  "no 'price data is down' record after two missed bars")
            self.alerts.wait(start, "Price data is back", 1500)
            detail += "; outage recorded, and 'price data is back' reached the phone"
        return detail

    def data_outages(self) -> int:
        with contextlib.closing(sqlite3.connect(f"file:{DB}?mode=ro", uri=True,
                                                timeout=30)) as db:
            rows = db.execute("SELECT * FROM events").fetchall()
        return sum("No usable price data" in repr(row) for row in rows)

    # ── update and rollback ─────────────────────────────────

    def git(self, *args: str, cwd: Path = ROOT) -> str:
        code, out = run("git", "-c", "user.name=ci", "-c", "user.email=ci@example.invalid",
                        *args, cwd=cwd)
        check(code == 0, f"git {' '.join(args)} failed: {out[-400:]}")
        return out

    def prepare_origin(self) -> Path:
        """A local copy stands in for GitHub, so new versions can be published."""
        base = Path(os.environ.get("RUNNER_TEMP") or ROOT.parent) / "endurance"
        origin, newer = base / "origin.git", base / "newer"
        if not newer.exists():
            self.git("checkout", "-q", "-B", "main")
            self.git("clone", "-q", "--bare", ".", str(origin))
            self.git("remote", "set-url", "origin", str(origin))
            self.git("clone", "-q", str(origin), str(newer))
        return newer

    def publish(self, name: str, change: Callable[[Path], object]) -> None:
        newer = self.prepare_origin()
        self.git("pull", "-q", "origin", "main", cwd=newer)
        change(newer)
        self.git("add", "-A", cwd=newer)
        self.git("commit", "-q", "-m", name, cwd=newer)
        self.git("push", "-q", "origin", "main", cwd=newer)

    def update_and_rollback(self, offline: bool = False) -> str:
        marker = f"NEWER-{int(time.time())}"
        self.publish(marker, lambda repo: (repo / marker).write_text("new\n", encoding="utf-8"))
        if offline:
            self.block()
        try:
            code, out = powershell("update.ps1", "-Unchecked")
            print(out, flush=True)
            check(code == 0 and (ROOT / marker).exists(), f"update failed: {out[-600:]}")
            self.up(300)
            self.invariants()
            code, out = powershell("rollback.ps1")
            print(out, flush=True)
            check(code == 0 and not (ROOT / marker).exists(), f"rollback failed: {out[-600:]}")
            self.up(300)
        finally:
            if offline:
                self.unblock()
        return "updated and went back" + (" with no network" if offline else "")

    def broken_update(self) -> str:
        entry = Path("deploy") / "windows" / "engine_entry.py"
        good = (ROOT / entry).read_text(encoding="utf-8")

        def break_it(repo: Path) -> None:
            text = good.replace('if __name__ == "__main__":\n',
                                'if __name__ == "__main__":\n    raise SystemExit(3)\n')
            (repo / entry).write_text(text, encoding="utf-8")

        head = self.git("rev-parse", "HEAD")
        self.publish("broken on purpose", break_it)
        try:
            code, out = powershell("update.ps1", "-Unchecked")
            print(out, flush=True)
        finally:
            self.publish("repaired", lambda repo: (repo / entry).write_text(
                good, encoding="utf-8"))
        check(code != 0 and "previous version has been put back" in out,
              f"a broken update was not undone: {out[-600:]}")
        check(self.git("rev-parse", "HEAD") == head, "the old version is not checked out")
        self.up(300)
        return "a version that does not start was put back"

    # ── records at the end ──────────────────────────────────

    def stored_records(self) -> str:
        code, out = run(venv_python(), "-c", "from trading_ai.main import cli; cli()",
                        "audit", "verify")
        check(code == 0, f"audit verify failed: {out[-600:]}")
        with contextlib.closing(sqlite3.connect(f"file:{DB}?mode=ro", uri=True,
                                                timeout=30)) as db:
            state = db.execute("PRAGMA integrity_check").fetchone()[0]
        check(state == "ok", f"database integrity: {state}")
        until(lambda: list((ROOT / "data" / "backups").glob("*")), 4200, "no backup was taken",
              every=30)
        check(not re.search(r"(backup|dr_drill)\.py failed", log_text()),
              "the appliance log reports a failed backup step")
        counts = ", ".join(f"{len(rows)} {table}" for table, rows in self.known.items() if rows)
        return f"hash chains and integrity hold; backup taken; {counts}"

    def soak(self, seconds: float) -> str:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            check(healthy(), "the engine stopped answering on its own")
            self.sample()
            time.sleep(min(60.0, max(1.0, end - time.monotonic())))
        return f"ran {seconds / 60:.0f} min undisturbed"

    # ── the run ─────────────────────────────────────────────

    def go(self, hours: float) -> int:
        deadline = self.began + hours * 3600
        self.scenario("Fresh install, no keys", self.fresh_install)
        self.scenario("Alerts and 24-hour symbols", self.configure)
        self.scenario("Engine killed", self.engine_killed)
        self.scenario("Engine keeps dying", self.engine_keeps_dying)
        self.scenario("Engine hangs", self.engine_hung)
        self.scenario("Supervisor killed", self.supervisor_killed)
        self.scenario("Everything killed", self.everything_killed)
        self.scenario("Started twice", self.started_twice)
        self.scenario("Update and rollback", self.update_and_rollback)
        self.scenario("Network lost", lambda: self.network_cut(3))
        if hours:
            self.scenario("Stopped on purpose", self.stop_stays_stopped)
            self.scenario("Broken update", self.broken_update)
            self.scenario("Update with no network",
                          lambda: self.update_and_rollback(offline=True))
            self.scenario("Network lost for 35 minutes", lambda: self.network_cut(35))
            chaos = [("Engine killed", self.engine_killed),
                     ("Engine hangs", self.engine_hung),
                     ("Supervisor killed", self.supervisor_killed),
                     ("Everything killed", self.everything_killed),
                     ("Update and rollback", self.update_and_rollback),
                     ("Network lost", lambda: self.network_cut(5))]
            picker = random.Random(1)
            while time.monotonic() < deadline - 900:
                self.scenario("Quiet running",
                              lambda: self.soak(min(picker.uniform(600, 1200),
                                                    deadline - time.monotonic() - 600)))
                name, body = picker.choice(chaos)
                self.scenario(name, body)
        self.scenario("Records and backup", self.stored_records)
        return self.report()

    def report(self) -> int:
        failed = sum(outcome == "FAIL" for _, outcome, _ in self.results)
        lines = [f"## Endurance run: {len(self.results) - failed} passed, {failed} failed, "
                 f"{(time.monotonic() - self.began) / 60:.0f} minutes", "",
                 f"Price data: {self.provider}.", "", "| Test | Result | Detail |",
                 "|---|---|---|"]
        for name, outcome, detail in self.results:
            flat = " ".join(detail.split()).replace("|", "/")
            lines.append(f"| {name} | {outcome} | {flat[:300]} |")
        if self.samples:
            memory = [mb for _, mb, _ in self.samples]
            handles = [n for _, _, n in self.samples]
            lines += ["", f"Memory of supervisor and engine: first {memory[0]:.0f} MB, "
                          f"last {memory[-1]:.0f} MB, peak {max(memory):.0f} MB. "
                          f"Open handles: first {handles[0]}, last {handles[-1]}, "
                          f"peak {max(handles)}."]
        console = ROOT / "logs"
        sizes = ", ".join(f"{p.name} {p.stat().st_size / 1e6:.1f} MB"
                          for p in sorted(console.glob("*.log*")))
        lines += [f"Logs: {sizes}. Database {DB.stat().st_size / 1e6:.1f} MB.",
                  f"Alerts received: {len(self.alerts.received)}.", "",
                  "Not shown by a hosted machine: sleep, lid, battery, Wi-Fi, "
                  "starting after a reboot."]
        text = "\n".join(lines)
        print(text, flush=True)
        (ROOT / "data" / "endurance_report.md").write_text(text + "\n", encoding="utf-8")
        if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(summary, "a", encoding="utf-8") as handle:
                handle.write(text + "\n")
        counts: dict[str, int] = {}
        for _, title, _ in self.alerts.received:
            counts[title] = counts.get(title, 0) + 1
        say(f"Alerts by title: {counts}")
        return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Break the appliance and check it heals.")
    parser.add_argument("--hours", type=float, default=0.0,
                        help="0 runs the short regular check")
    parser.add_argument("--data", default="synthetic", choices=["synthetic", "yfinance"])
    parser.add_argument("--yes-this-machine-is-disposable", action="store_true")
    args = parser.parse_args(argv)
    if sys.platform != "win32" or not args.yes_this_machine_is_disposable:
        parser.error("runs only on a disposable Windows machine "
                     "(--yes-this-machine-is-disposable)")
    endurance = Endurance(args.data)
    try:
        return endurance.go(args.hours)
    finally:
        endurance.unblock()


if __name__ == "__main__":
    sys.exit(main())
