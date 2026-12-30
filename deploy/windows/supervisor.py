"""
Keeps the paper-trading engine running on an unattended Windows laptop.

Task Scheduler starts this at boot (deploy/windows/install.ps1). It

* starts ``trading-ai run --paper`` and restarts it after a crash or a hang
  (``/healthz`` on 127.0.0.1 stops answering), with growing delays;
* never starts live trading: ``--live`` is not reachable from any setting, and
  the live confirmation variable is blanked in the engine's environment;
* takes a daily backup and proves it restores (scripts/backup.py, dr_drill.py);
* records each day's intended orders before the outcome (forward_report.py);
* scans the whole US market after each close (market_scan.py);
* writes data/health.json and sends a phone alert (ntfy) when it gets worse;
* says "still alive" once a day, and pings TRADING_HEARTBEAT_URL (if set) while
  the engine answers, so an outside service can notice the laptop going silent;
* stops cleanly when data/appliance.stop appears.

Needs no network, API key or LLM. Settings come from .env or the environment:
TRADING_AI_SYMBOLS, _TIMEFRAME, _BROKER (paper|alpaca), _PAPER_BOOK, _TRADE.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import psutil
from loguru import logger

from trading_ai.notify.base import Priority
from trading_ai.runtime import health
from trading_ai.runtime.lease import EXIT_LEASE_HELD
from trading_ai.settings import apply_file_secrets, install_redaction, load_env_file
from trading_ai.storage.store import resolve_database_url
from trading_ai.universe.scan import last_completed_session

ROOT = Path(__file__).resolve().parents[2]
ENTRY = Path(__file__).with_name("engine_entry.py")
PAPER_URL = "https://paper-api.alpaca.markets"


class Watchdog:
    """When to kill a hung engine and how long to wait before a restart."""

    def __init__(self, grace: float = 300.0, max_failures: int = 4,
                 min_delay: float = 5.0, max_delay: float = 300.0,
                 stable_after: float = 600.0) -> None:
        self.grace = grace                  # start-up time before health counts
        self.max_failures = max_failures    # consecutive bad probes = hung
        self.min_delay = min_delay
        self.max_delay = max_delay
        self.stable_after = stable_after    # an uptime this long forgets past crashes
        self.failures = 0
        self.crashes = 0
        self._was_healthy = False
        self._refusals = 0

    def started(self) -> None:
        self.failures = 0
        self._was_healthy = False

    def probe(self, healthy: bool, uptime: float) -> bool:
        """Record one health probe; True means the engine should be killed."""
        if healthy:
            self._was_healthy = True
            self.failures = 0
            return False
        if not self._was_healthy and uptime < self.grace:
            return False
        self.failures += 1
        return self.failures >= self.max_failures

    def restart_delay(self, exit_code: int, uptime: float) -> float:
        if uptime >= self.stable_after:
            self.crashes = 0
        if exit_code == EXIT_LEASE_HELD:     # another engine, or a lease not yet expired
            # A dead engine's lease runs out within 30 s; after that it is a real rival.
            self._refusals += 1
            return 15.0 if self._refusals <= 2 else 60.0
        self._refusals = 0
        self.crashes += 1
        return float(min(self.max_delay, self.min_delay * 2 ** min(self.crashes - 1, 10)))


def engine_command(env: Mapping[str, str], port: int, dashboard: bool = True) -> list[str]:
    """The engine command line. Always paper: there is no way to ask for live here."""
    broker = env.get("TRADING_AI_BROKER") or "paper"
    if broker not in ("paper", "alpaca"):
        raise ValueError("TRADING_AI_BROKER must be paper or alpaca")
    cmd = [sys.executable, str(ENTRY), "--log-level", "INFO",
           "--log-file", str(Path("logs") / "engine.log"), "run",
           "--symbols", env.get("TRADING_AI_SYMBOLS") or "AAPL,MSFT",
           "--timeframe", env.get("TRADING_AI_TIMEFRAME") or "1d",   # what was backtested
           "--broker", broker, "--paper",
           "--with-api", "--api-host", "127.0.0.1", "--api-port", str(port)]
    if (env.get("TRADING_AI_TRADE") or "true").strip().lower() in ("false", "0", "no"):
        cmd.append("--no-trade")
    if dashboard:
        cmd.append("--with-dashboard")
    return cmd


def engine_environment(base: Mapping[str, str], dotenv: Mapping[str, str]) -> dict[str, str]:
    """
    The engine's environment. Values set here win over ``.env``, because the
    CLI never overrides a variable that already exists.
    """
    env = dict(base)
    env["TRADING_AI_CONFIRM_LIVE"] = ""      # paper lock
    env["TRADING_AI_MODE"] = "paper"
    env["ALPACA_BASE_URL"] = PAPER_URL
    env["TRADING_API_HOST"] = "127.0.0.1"    # loopback only; Tailscale serves it
    env["DASHBOARD_HOST"] = "127.0.0.1"
    env["PYTHONUTF8"] = "1"                  # redirected output would be cp1252
    env["PYTHONUNBUFFERED"] = "1"
    book = env.get("TRADING_AI_PAPER_BOOK") or "main"
    if (env.get("TRADING_AI_BROKER") or "paper") == "paper" and book != "none":
        env["TRADING_AI_PAPER_BOOK"] = book
    else:
        env["TRADING_AI_PAPER_BOOK"] = ""
    if not any(env.get(k) or dotenv.get(k)
               for k in ("TRADING_API_TOKEN", "TRADING_API_TOKEN_FILE")):
        # The watchdog needs /healthz, and the API will not start without a
        # token. This one lives only in the child process and is never stored;
        # create a real one with `trading-ai mobile-token` to pair a phone.
        env["TRADING_API_TOKEN"] = secrets.token_urlsafe(32)
    return env


def probe_health(port: int, timeout: float = 10.0) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never proxy loopback
    try:
        with opener.open(f"http://127.0.0.1:{port}/healthz", timeout=timeout) as resp:
            return bool(resp.status == 200)
    except (OSError, http.client.HTTPException):
        return False


def loop_running(port: int, timeout: float = 10.0) -> bool:
    """
    Whether an unhealthy engine says its loop still runs (its database broke). It is
    still checking stops, and a restart would refuse to start, so it is left alone.
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/healthz", timeout=timeout):
            return True
    except urllib.error.HTTPError as exc:
        with contextlib.suppress(OSError, ValueError, AttributeError,
                                 http.client.HTTPException):
            return bool(json.loads(exc.read()).get("loop") == "running")
        return False
    except (OSError, http.client.HTTPException):
        return False


def kill_tree(pid: int) -> None:
    try:
        parent = psutil.Process(pid)
        procs = [*parent.children(recursive=True), parent]
    except psutil.NoSuchProcess:
        return
    for p in procs:
        with contextlib.suppress(psutil.NoSuchProcess):
            p.kill()
    psutil.wait_procs(procs, timeout=10)


# ── pid files: one supervisor, and no orphaned engine ───────


def write_pid(path: Path, pid: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{pid} {psutil.Process(pid).create_time()}\n", encoding="utf-8")


def read_pid(path: Path) -> int | None:
    """The pid in ``path`` if that same process is still running (pids get reused)."""
    try:
        pid_text, created = path.read_text(encoding="utf-8").split()
        pid = int(pid_text)
        if abs(psutil.Process(pid).create_time() - float(created)) > 1.0:
            return None
    except (OSError, ValueError, psutil.Error):
        return None
    return pid


def keep_awake() -> None:
    """Ask Windows not to sleep while this process lives (no admin rights needed)."""
    if sys.platform != "win32":
        return
    import ctypes

    es_continuous, es_system_required = 0x80000000, 0x00000001
    ctypes.windll.kernel32.SetThreadExecutionState(es_continuous | es_system_required)


def send_alert(title: str, message: str, priority: Priority = "high",
               tags: tuple[str, ...] = ("warning",)) -> bool:
    try:
        from trading_ai.notify.base import Alert
        from trading_ai.notify.ntfy import NtfyNotifier

        notifier = NtfyNotifier.from_env()
        if notifier is None:
            return False
        return bool(notifier.send(Alert(title=title, message=message, priority=priority,
                                        tags=tags, kind="appliance")))
    except Exception as exc:  # noqa: BLE001 - alerts must never stop the supervisor
        logger.warning(f"Alert not sent: {exc}")
        return False


def ping_heartbeat(url: str, timeout: float = 10.0) -> bool:
    """Tell an outside "dead man's switch" we are here. The URL is a secret: never logged."""
    if not url.lower().startswith("https://"):
        logger.warning("TRADING_HEARTBEAT_URL must start with https://; not pinged")
        return False
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return bool(200 <= resp.status < 300)
    except (OSError, ValueError, http.client.HTTPException) as exc:
        logger.warning(f"Heartbeat ping failed: {type(exc).__name__}")
        return False


ALIVE_HOUR = 8      # local time: the daily "still alive" message goes out after this


class Supervisor:
    def __init__(self, port: int = 8765, dashboard: bool = True, probe_every: float = 30.0,
                 health_every: float = 300.0, stop_timeout: float = 60.0,
                 watchdog: Watchdog | None = None) -> None:
        self.port = port
        self.dashboard = dashboard
        self.probe_every = probe_every
        self.health_every = health_every
        self.stop_timeout = stop_timeout
        self.watchdog = watchdog or Watchdog()
        self.stop_file = Path("data/appliance.stop")
        self.engine_pid = Path("data/engine.pid")
        self.supervisor_pid = Path("data/supervisor.pid")
        self.console_log = Path("logs/engine-console.log")
        self.child: subprocess.Popen[bytes] | None = None
        self.stopping = threading.Event()
        self._backup_thread: threading.Thread | None = None
        self._last_backup_try = float("-inf")
        self._record_thread: threading.Thread | None = None
        self._last_record_try = float("-inf")
        self._scan_thread: threading.Thread | None = None
        self._last_scan_try = float("-inf")
        self._scanned_session = ""
        self._reported: dict[str, str] = {}
        self._tell_restart = False

    # ── engine process ──────────────────────────────────────

    def start_engine(self) -> None:
        dotenv = load_env_file(".env", {})
        base = dict(os.environ)
        env = engine_environment(base, dotenv)
        cmd = engine_command({**dotenv, **base}, self.port, self.dashboard)
        log = self.console_log
        log.parent.mkdir(parents=True, exist_ok=True)
        if log.exists() and log.stat().st_size > 10 * 1024 * 1024:
            os.replace(log, log.with_name(log.name + ".1"))
        flags = 0
        if sys.platform == "win32":
            flags = subprocess.CREATE_NEW_PROCESS_GROUP
        with log.open("ab") as out:
            self.child = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                          stderr=subprocess.STDOUT, creationflags=flags)
        write_pid(self.engine_pid, self.child.pid)
        self.watchdog.started()
        logger.info(f"Engine started (pid {self.child.pid})")

    def stop_engine(self) -> None:
        """Ask the engine to shut down cleanly; kill it if it does not."""
        child = self.child
        if child is None or child.poll() is not None:
            return
        if sys.platform == "win32":
            interrupt = signal.CTRL_BREAK_EVENT
        else:
            interrupt = signal.SIGTERM
        try:
            child.send_signal(interrupt)
            child.wait(self.stop_timeout)
            logger.info(f"Engine stopped (exit {child.returncode})")
        except (OSError, subprocess.TimeoutExpired):
            logger.warning("Engine did not stop in time; killing it")
            kill_tree(child.pid)
            child.wait(10)

    # ── backup and health ───────────────────────────────────

    def backup_due(self, now: float) -> bool:
        if self._backup_thread is not None and self._backup_thread.is_alive():
            return False
        if now - self._last_backup_try < 3600:
            return False
        db = health.sqlite_path(resolve_database_url())
        if db is not None and not db.exists():
            return False
        age = health.newest_backup_age_hours(self.backup_dir())
        return age is None or age >= 24

    @staticmethod
    def backup_dir() -> Path:
        return Path(os.environ.get("TRADING_AI_BACKUP_DIR") or "data/backups")

    def backup(self) -> bool:
        """One backup, then a restore into a scratch database to prove it works."""
        env = {**os.environ, "PYTHONUTF8": "1"}
        for args in (["backup.py", "create"], ["dr_drill.py", "--no-notify", "run"],
                     ["backup.py", "copy"]):
            cmd = [sys.executable, str(ROOT / "scripts" / args[0]), *args[1:]]
            try:
                result = subprocess.run(cmd, env=env, capture_output=True, text=True,
                                        encoding="utf-8", errors="replace", timeout=1800)
                failed = result.returncode != 0
                output = (result.stdout + result.stderr).strip()
            except (OSError, subprocess.TimeoutExpired) as exc:
                failed, output = True, str(exc)
            if failed:
                logger.error(f"{args[0]} failed: {output[-2000:]}")
                send_alert("Trading backup failed", f"{args[0]} failed; see the appliance log.")
                return False
        logger.info("Backup taken and restore test passed")
        return True

    # ── forward record ──────────────────────────────────────

    def record_due(self, now: float) -> bool:
        """Hourly: the script itself writes each trading day exactly once."""
        if self._record_thread is not None and self._record_thread.is_alive():
            return False
        if os.environ.get("TRADING_AI_DATA_PROVIDER", "").lower() == "synthetic":
            return False    # invented prices are not forward evidence
        return now - self._last_record_try >= 3600

    def record_forward(self) -> bool:
        symbols = os.environ.get("TRADING_AI_SYMBOLS") or "AAPL,MSFT"
        cmd = [sys.executable, str(ROOT / "scripts" / "forward_report.py"),
               "record", "--symbols", symbols]
        try:
            result = subprocess.run(cmd, env={**os.environ, "PYTHONUTF8": "1"},
                                    capture_output=True, text=True, encoding="utf-8",
                                    errors="replace", timeout=1800)
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning(f"Forward record failed, will retry: {exc}")
            return False
        output = (result.stdout + result.stderr).strip()[-500:]
        if result.returncode != 0:
            logger.warning(f"Forward record not written, will retry: {output}")
        else:
            self.write_forward_report()
        return result.returncode == 0

    def write_forward_report(self) -> None:
        """Leave the plain-words report in data/ for the owner to open."""
        cmd = [sys.executable, str(ROOT / "scripts" / "forward_report.py"),
               "report", "--out", str(ROOT / "data" / "forward_report.md")]
        try:
            subprocess.run(cmd, env={**os.environ, "PYTHONUTF8": "1"}, capture_output=True,
                           timeout=600)
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning(f"Forward report not written: {exc}")

    # ── market scan ─────────────────────────────────────────

    def scan_due(self, now: float) -> bool:
        """Once per closed session; hourly again until the script finishes it."""
        if self._scan_thread is not None and self._scan_thread.is_alive():
            return False
        if os.environ.get("TRADING_AI_DATA_PROVIDER", "").lower() == "synthetic":
            return False
        if now - self._last_scan_try < 3600:
            return False
        return last_completed_session(datetime.now(UTC)) != self._scanned_session

    def scan_market(self) -> bool:
        session = last_completed_session(datetime.now(UTC))
        # A first scan takes hours; each attempt stops itself and the next resumes.
        cmd = [sys.executable, str(ROOT / "scripts" / "market_scan.py"),
               "run", "--max-minutes", "50"]
        try:
            result = subprocess.run(cmd, env={**os.environ, "PYTHONUTF8": "1"},
                                    capture_output=True, text=True, encoding="utf-8",
                                    errors="replace", timeout=5400)
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning(f"Market scan failed, will retry: {exc}")
            return False
        if result.returncode != 0:
            output = (result.stdout + result.stderr).strip()[-500:]
            logger.warning(f"Market scan not finished, will retry: {output}")
            return False
        self._scanned_session = session
        logger.info(f"Market scan finished for {session}")
        return True

    def still_alive(self, report: health.Report, now: datetime | None = None) -> None:
        """One message a day. Its absence is the sign that the laptop has stopped."""
        now = now or datetime.now().astimezone()
        sent = Path("data/alive-sent")
        today = now.date().isoformat()
        if now.hour < ALIVE_HOUR or (sent.exists()
                                     and sent.read_text(encoding="utf-8") == today):
            return
        engine = "answering" if probe_health(self.port) else "NOT answering"
        worse = [f"{c.name}: {c.detail}" for c in report.checks
                 if c.status in (health.WARN, health.CRITICAL)]
        message = f"Engine {engine}. " + ("; ".join(worse) or "No health warnings.")
        if send_alert("Trading laptop is alive", message, "low", ("green_circle",)):
            sent.parent.mkdir(parents=True, exist_ok=True)
            sent.write_text(today, encoding="utf-8")

    def heartbeat(self) -> None:
        url = os.environ.get("TRADING_HEARTBEAT_URL", "").strip()
        if url and probe_health(self.port):    # silence is how a dead engine is noticed
            ping_heartbeat(url)

    def check_health(self) -> None:
        report = health.collect()
        health.write_report(report, Path("data/health.json"))
        for c in report.checks:
            before = self._reported.get(c.name, health.OK)
            unsent = False
            if c.status in (health.WARN, health.CRITICAL) and c.status != before:
                logger.warning(f"Health {c.name}: {c.status} ({c.detail})")
                # No backup yet is normal in the first minutes of a new install.
                if c.name != "backup" or c.status == health.CRITICAL:
                    sent = send_alert(f"Appliance {c.name} {c.status}", c.detail)
                    # Offline: say it again next round instead of losing it.
                    unsent = not sent and bool(os.environ.get("TRADING_NOTIFY_NTFY_TOPIC"))
            if c.status != health.UNKNOWN and not unsent:
                self._reported[c.name] = c.status
        if self._tell_restart and send_alert(
                "Trading laptop restarted unexpectedly",
                "The supervisor did not shut down properly last time (power cut, crash or "
                "Windows restart). It is running again."):
            self._tell_restart = False
        self.still_alive(report)
        self.heartbeat()

    def _housekeeping(self) -> None:
        try:
            self.check_health()
            now = time.monotonic()
            if self.backup_due(now):
                self._last_backup_try = now
                self._backup_thread = threading.Thread(target=self.backup, name="backup")
                self._backup_thread.start()
            if self.record_due(now):
                self._last_record_try = now
                # Daemon: a half-finished attempt is simply retried after a restart.
                self._record_thread = threading.Thread(
                    target=self.record_forward, name="forward-record", daemon=True)
                self._record_thread.start()
            if self.scan_due(now):
                self._last_scan_try = now
                self._scan_thread = threading.Thread(
                    target=self.scan_market, name="market-scan", daemon=True)
                self._scan_thread.start()
        except Exception as exc:  # noqa: BLE001 - never let housekeeping stop the watchdog
            logger.error(f"Housekeeping failed: {exc}")

    # ── main loop ───────────────────────────────────────────

    def _should_stop(self) -> bool:
        return self.stopping.is_set() or self.stop_file.exists()

    def _wait(self, seconds: float) -> bool:
        """Sleep, watching for a stop request. True means stop."""
        end = time.monotonic() + seconds
        while not self._should_stop():
            left = end - time.monotonic()
            if left <= 0:
                return False
            self.stopping.wait(min(1.0, left))
        return True

    def watch(self) -> None:
        """Follow the running engine until it exits, hangs or a stop is asked for."""
        assert self.child is not None
        started = time.monotonic()
        next_probe = started + self.probe_every
        next_health = started
        while self.child.poll() is None:
            now = time.monotonic()
            if now >= next_health:
                self._housekeeping()
                next_health = now + self.health_every
            if now >= next_probe:
                next_probe = now + self.probe_every
                alive = probe_health(self.port) or loop_running(self.port)
                if self.watchdog.probe(alive, now - started):
                    logger.error("Engine is not responding; killing it")
                    send_alert("Trading engine hung", "Not responding; restarting it.")
                    kill_tree(self.child.pid)
                    break
            if self._wait(min(1.0, self.probe_every)):
                return
        code = self.child.wait()
        if self._should_stop():
            return
        delay = self.watchdog.restart_delay(code, time.monotonic() - started)
        logger.warning(f"Engine exited with code {code}; restarting in {delay:.0f} s")
        if self.watchdog.crashes == 3:
            send_alert("Trading engine keeps stopping",
                       f"3 restarts in a row, last exit code {code}. See logs/.")
        self._wait(delay)

    def run(self) -> int:
        if self.stop_file.exists():
            logger.info(f"{self.stop_file} exists; not starting (start.ps1 removes it)")
            return 0
        other = read_pid(self.supervisor_pid)
        if other is not None and other != os.getpid():
            logger.info(f"A supervisor is already running (pid {other})")
            return 0
        # A clean stop removes this file, so finding it means the last one died.
        self._tell_restart = other is None and self.supervisor_pid.exists()
        if self._tell_restart:
            logger.warning("The last supervisor did not shut down properly")
        write_pid(self.supervisor_pid, os.getpid())
        orphan = read_pid(self.engine_pid)
        if orphan is not None:     # left behind if the last supervisor was killed
            logger.warning(f"Stopping an engine left over from before (pid {orphan})")
            kill_tree(orphan)
        keep_awake()
        try:
            while not self._should_stop():
                try:
                    self.start_engine()
                except (OSError, ValueError, psutil.Error) as exc:
                    logger.error(f"Could not start the engine: {exc}")
                    self._wait(60)
                    continue
                self.watch()
        finally:
            self.stop_engine()
            if self._backup_thread is not None:
                self._backup_thread.join(timeout=60)
            self.engine_pid.unlink(missing_ok=True)
            self.supervisor_pid.unlink(missing_ok=True)
        logger.info("Supervisor stopped")
        return 0


def setup_logging(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handler: Any = RotatingFileHandler(path, maxBytes=5 * 1024 * 1024, backupCount=5,
                                       encoding="utf-8")
    logger.add(handler, format="{time:YYYY-MM-DD HH:mm:ss} {level} {message}", level="INFO")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the paper engine unattended.")
    parser.add_argument("--api-port", type=int, default=None)
    parser.add_argument("--no-dashboard", action="store_true")
    parser.add_argument("--probe-every", type=float, default=30.0)
    args = parser.parse_args(argv)

    os.chdir(ROOT)           # data/, logs/, config/ and .env are relative to the repo
    load_env_file(".env")    # for ntfy, backup and database settings
    apply_file_secrets()
    install_redaction()
    setup_logging(Path("logs/appliance.log"))
    supervisor = Supervisor(port=args.api_port or int(os.environ.get("TRADING_API_PORT", "8765")),
                            dashboard=not args.no_dashboard, probe_every=args.probe_every)
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: supervisor.stopping.set())
    return supervisor.run()


if __name__ == "__main__":
    sys.exit(main())
