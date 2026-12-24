"""
Guided settings and a plain-words check for the Windows appliance.

    python deploy/windows/configure.py configure   # Alpaca paper keys, phone alerts
    python deploy/windows/configure.py check       # what works and what does not

Everything typed here is stored only in ``.env`` on this computer. Only Alpaca
*paper* keys are accepted, and they are only ever sent to Alpaca's paper server.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from importlib import metadata
from pathlib import Path

from packaging.markers import Marker

from trading_ai.runtime import health
from trading_ai.settings import BY_NAME, apply_file_secrets, load_env_file

ROOT = Path(__file__).resolve().parents[2]
PAPER_URL = "https://paper-api.alpaca.markets"
DASHBOARD_URL = "http://127.0.0.1:8050"
TASK_NAME = "TradingAI"

WORKS, BROKEN, OFF = "WORKS", "PROBLEM", "NOT YET"
Ask = Callable[[str], str]


# ── .env ────────────────────────────────────────────────────


def set_env(path: Path, values: Mapping[str, str]) -> None:
    """Set variables in ``.env``, keeping every other line.

    The file is rewritten in place, not replaced: a new file would lose the
    access rules install.ps1 put on this one.
    """
    lines = path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
    left = dict(values)
    out = []
    for line in lines:
        match = re.match(r"\s*(?:export\s+)?([A-Za-z_]\w*)\s*=", line)
        name = match.group(1) if match else None
        if name in values:
            if name in left:
                out.append(f"{name}={left.pop(name)}")
            continue          # drop later duplicates of a name we set
        out.append(line)
    out += [f"{name}={value}" for name, value in left.items()]
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


# ── Alpaca ──────────────────────────────────────────────────


def alpaca_account(key: str, secret: str, timeout: float = 15.0) -> dict[str, object]:
    """The paper account for these keys. PermissionError when Alpaca refuses them."""
    request = urllib.request.Request(
        f"{PAPER_URL}/v2/account",
        headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return dict(json.load(response))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise PermissionError("Alpaca did not accept these keys") from None
        raise


def ask_alpaca(env_file: Path, ask: Ask, ask_secret: Ask,
               account: Callable[[str, str], dict[str, object]] = alpaca_account) -> bool:
    print("\n1. Alpaca paper account (free, practice money only)")
    print("   Keys: https://app.alpaca.markets  > switch to Paper > API Keys.")
    print("   Press Enter to skip and use a practice account kept on this laptop.")
    print("   To paste, right-click in this window (Ctrl+V may not work for hidden input).")
    while True:
        key = ask_secret("   Paper API key (hidden): ").strip()
        if not key:
            print("   Skipped.")
            return False
        if not key.startswith("PK"):
            print("   That is not a paper key: paper keys start with PK. "
                  "Keys for real money are never accepted.")
            continue
        secret = ask_secret("   Paper secret key (hidden): ").strip()
        if not secret or any(c.isspace() or not c.isprintable() or c in "\"'#" for c in key + secret):
            print("   A key is missing or did not paste cleanly. Try again.")
            continue
        try:
            info = account(key, secret)
            print(f"   Accepted. Paper account equity: ${float(str(info['equity'])):,.2f}")
        except PermissionError:
            print("   Alpaca did not accept these keys. Check them and try again.")
            continue
        except (OSError, ValueError, KeyError) as exc:
            print(f"   Could not reach Alpaca to check them ({type(exc).__name__}).")
            if ask("   Save them anyway? [y/N] ").strip().lower() != "y":
                continue
        set_env(env_file, {"ALPACA_API_KEY": key, "ALPACA_SECRET_KEY": secret,
                           "ALPACA_BASE_URL": PAPER_URL, "TRADING_AI_BROKER": "alpaca"})
        return True


# ── Dashboard ───────────────────────────────────────────────


def ensure_dashboard_password(env_file: Path, current: str) -> str:
    """Save a password the owner can read. Without one the unattended dashboard
    is locked with a throwaway token that nobody ever sees."""
    password = current or secrets.token_urlsafe(12)
    if not current:
        set_env(env_file, {"TRADING_DASHBOARD_PASSWORD": password})
    print(f"\nDashboard: open {DASHBOARD_URL} in a browser on this laptop.")
    print(f"   Password: {password}")
    print("   It is saved in .env as TRADING_DASHBOARD_PASSWORD.")
    return password


# ── Phone app address ───────────────────────────────────────


def tailscale_address() -> str | None:
    """``https://machine.tailnet.ts.net`` when Tailscale is signed in here."""
    exe = shutil.which("tailscale")
    if exe is None:
        return None
    try:
        status = json.loads(_run(exe, "status", "--json") or "{}")
        running = status.get("BackendState") == "Running"
        name = str(status.get("Self", {}).get("DNSName") or "").rstrip(".")
    except (ValueError, AttributeError):
        return None
    return f"https://{name}" if running and name else None


def ensure_public_url(env_file: Path, current: str,
                      detect: Callable[[], str | None] = tailscale_address) -> str | None:
    """Save the address ``trading-ai pair`` puts in its QR code. The service
    itself stays on 127.0.0.1; only ``tailscale serve`` makes it reachable."""
    url = current or detect()
    if url and not current:
        set_env(env_file, {"TRADING_API_PUBLIC_URL": url})
        print(f"\nPhone app address (your own Tailscale devices only): {url}")
    elif not url:
        print("\nPhone app (optional): install Tailscale, sign in, then run setup.ps1 again.")
    return url


# ── Phone alerts ────────────────────────────────────────────


def send_test_alert(topic: str) -> bool:
    from trading_ai.notify.base import Alert
    from trading_ai.notify.ntfy import NtfyNotifier

    def get(name: str) -> str | None:
        return topic if name == "TRADING_NOTIFY_NTFY_TOPIC" else os.environ.get(name)

    notifier = NtfyNotifier.from_env(get)
    return notifier is not None and notifier.send(Alert(
        title="Trading laptop", message="Test alert. Alerts will arrive here.",
        kind="appliance"))


def ask_alerts(env_file: Path, current: str, ask: Ask,
               send: Callable[[str], bool] = send_test_alert) -> None:
    print("\n2. Phone alerts")
    print("   Install the free 'ntfy' app on your phone (Android or iPhone).")
    topic = current or f"trading-{secrets.token_hex(12)}"
    print(f"   In the app press + and subscribe to this topic:\n\n       {topic}\n")
    print("   Keep it to yourself: anyone who knows it can read your alerts.")
    answer = ask("   Press Enter when subscribed (or type skip): ").strip().lower()
    if answer == "skip":
        print("   Skipped. No alerts will reach your phone.")
        return
    set_env(env_file, {"TRADING_NOTIFY_NTFY_TOPIC": topic})
    while True:
        try:
            sent = send(topic)
        except ValueError as exc:        # an unsafe or malformed ntfy setting
            print(f"   The alert settings are not usable: {exc}")
            return
        print("   Test alert sent." if sent else "   The test alert could not be sent.")
        if ask("   Did it arrive on the phone? [Y/n] ").strip().lower() != "n":
            return
        if ask("   Check the topic in the app, then Enter to resend (or skip): ").strip():
            return


# Asked only once the engine reads them (they are listed in the settings registry).
EXTRAS = (
    ("TRADING_HEARTBEAT_URL", "Outside 'still alive' check",
     "A web address from a monitoring service that warns you if the laptop goes quiet."),
    ("TRADING_AI_BACKUP_COPY_DIR", "Second place for backups",
     "A folder on a USB drive or in a synced folder, so losing the laptop loses nothing."),
)


def ask_extras(env_file: Path, current: Mapping[str, str], ask: Ask) -> None:
    for name, title, why in EXTRAS:
        if name not in BY_NAME:
            continue
        print(f"\n{title} (optional)\n   {why}")
        had = " to keep the saved one" if current.get(name) else " to skip"
        value = ask(f"   Paste it, or press Enter{had}: ").strip().strip('"')
        if value:
            set_env(env_file, {name: value})


def configure(env_file: Path, ask: Ask = input, ask_secret: Ask = getpass.getpass) -> None:
    current = load_env_file(env_file, {})
    if current.get("ALPACA_API_KEY") and ask(
            "\nAlpaca keys are already saved. Replace them? [y/N] ").strip().lower() != "y":
        print("Keeping the saved keys.")
    else:
        ask_alpaca(env_file, ask, ask_secret)
    ask_alerts(env_file, current.get("TRADING_NOTIFY_NTFY_TOPIC", ""), ask)
    ask_extras(env_file, current, ask)
    ensure_dashboard_password(env_file, current.get("TRADING_DASHBOARD_PASSWORD", ""))
    ensure_public_url(env_file, current.get("TRADING_API_PUBLIC_URL", ""))
    print("\nSaved on this laptop only, in .env.")


# ── The check ───────────────────────────────────────────────


@dataclass(frozen=True)
class Finding:
    state: str
    what: str
    detail: str


def _run(*command: str) -> str | None:
    """Output of a helper program, or None when it is missing or fails."""
    try:
        result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                                errors="replace", timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def check_task() -> Finding | None:
    if sys.platform != "win32":
        return None
    state = (_run("powershell", "-NoProfile", "-Command",
                  f"(Get-ScheduledTask -TaskName {TASK_NAME}).State") or "").strip()
    if state == "Running":
        return Finding(WORKS, "Starts by itself", "the scheduled task is running")
    if (ROOT / "data" / "appliance.stop").exists():
        return Finding(BROKEN, "Starts by itself", "you stopped it; run deploy\\windows\\start.ps1")
    detail = f"the scheduled task is {state.lower()}" if state else "not installed"
    return Finding(BROKEN, "Starts by itself", f"{detail}; run deploy\\windows\\setup.ps1")


def check_engine(port: int) -> Finding:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/healthz", timeout=10):
            return Finding(WORKS, "Trading engine", "running and responding")
    except OSError:
        return Finding(BROKEN, "Trading engine",
                       "not answering. Wait 5 minutes after a start; then see "
                       "logs\\engine-console.log")


def check_dashboard(env: Mapping[str, str]) -> Finding:
    name = "Dashboard"
    if not env.get("TRADING_DASHBOARD_PASSWORD"):
        return Finding(OFF, name, "no password you can use yet; run setup.ps1 to set one")
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"{DASHBOARD_URL}/login", timeout=10):
            pass
    except OSError:
        return Finding(BROKEN, name, "not answering; see logs\\engine-console.log")
    return Finding(WORKS, name, f"{DASHBOARD_URL} (password in .env)")


def check_broker(env: Mapping[str, str],
                 account: Callable[[str, str], dict[str, object]] = alpaca_account) -> Finding:
    if env.get("TRADING_AI_BROKER", "paper") != "alpaca":
        return Finding(WORKS, "Account", "practice money kept on this laptop (no Alpaca keys)")
    try:
        info = account(env.get("ALPACA_API_KEY", ""), env.get("ALPACA_SECRET_KEY", ""))
        return Finding(WORKS, "Account",
                       f"Alpaca paper account, equity ${float(str(info['equity'])):,.2f}")
    except PermissionError:
        return Finding(BROKEN, "Account", "Alpaca refuses the saved keys; run setup.ps1 again")
    except (OSError, ValueError, KeyError) as exc:
        return Finding(BROKEN, "Account", f"Alpaca cannot be reached ({type(exc).__name__})")


def check_prices(env: Mapping[str, str]) -> Finding:
    from trading_ai.core.models import TimeFrame
    from trading_ai.data import default_provider

    symbol = (env.get("TRADING_AI_SYMBOLS") or "AAPL").split(",")[0].strip().upper()
    if env.get("TRADING_AI_DATA_PROVIDER") == "synthetic":
        return Finding(BROKEN, "Price data", "set to invented test prices "
                       "(remove TRADING_AI_DATA_PROVIDER from .env)")
    now = datetime.now(UTC)
    try:
        bars = default_provider(cache_ttl_seconds=0).get_bars(
            symbol, TimeFrame.D1, start=(now - timedelta(days=14)).replace(tzinfo=None))
        newest = bars.index[-1].date()
    except Exception as exc:  # noqa: BLE001 - any provider failure is the finding
        return Finding(BROKEN, "Price data",
                       f"could not download {symbol} ({type(exc).__name__})")
    if (now.date() - newest).days > 5:
        return Finding(BROKEN, "Price data", f"newest {symbol} price is from {newest}")
    return Finding(WORKS, "Price data", f"{symbol} up to {newest}")


def check_alerts(env: Mapping[str, str]) -> Finding:
    if not env.get("TRADING_NOTIFY_NTFY_TOPIC"):
        return Finding(OFF, "Phone alerts", "not set up; run setup.ps1 again to add them")
    url = (env.get("TRADING_NOTIFY_NTFY_URL") or "https://ntfy.sh").rstrip("/")
    try:
        with urllib.request.urlopen(f"{url}/v1/health", timeout=10):  # noqa: S310
            return Finding(WORKS, "Phone alerts", "set up, and the alert server answers")
    except (OSError, ValueError):
        return Finding(BROKEN, "Phone alerts", "the alert server cannot be reached")


def funnel_ports(serve_json: str | None, ports: tuple[int, ...]) -> list[int] | None:
    """Which of ``ports`` Tailscale Funnel offers to the whole internet, going by
    ``tailscale serve status --json``. None when that can't be read."""
    if serve_json is None:
        return None
    try:
        top = json.loads(serve_json)
        # A `serve` or `funnel` left running in a window has its own section.
        configs = [top, *(top.get("Foreground") or {}).values()]
        public = {name for c in configs
                  for name, on in (c.get("AllowFunnel") or {}).items() if on}
        targets: list[str] = []
        for c in configs:
            for name in public:
                web = (c.get("Web") or {}).get(name) or {}
                targets += [h.get("Proxy") or "" for h in (web.get("Handlers") or {}).values()]
                tcp = (c.get("TCP") or {}).get(name.rsplit(":", 1)[-1]) or {}
                targets.append(tcp.get("TCPForward") or "")
        found = {int(m.group(1)) for t in targets
                 if (m := re.search(r"(?:^|:)(\d+)(?:/[^:]*)?$", t))}
    except (ValueError, AttributeError, TypeError):
        return None
    return sorted(found & set(ports))


def check_phone_access(env: Mapping[str, str], port: int) -> Finding:
    name = "Phone app access"
    exe = shutil.which("tailscale")
    if exe is None:
        return Finding(OFF, name, "Tailscale is not installed: https://tailscale.com/download")
    try:
        running = json.loads(_run(exe, "status", "--json") or "{}").get("BackendState")
    except ValueError:
        running = None
    if running != "Running":
        return Finding(BROKEN, name, "Tailscale is installed but not signed in")
    dashboard = int(DASHBOARD_URL.rsplit(":", 1)[-1])
    public = funnel_ports(_run(exe, "serve", "status", "--json"), (port, dashboard))
    if public:
        which = " and ".join(str(p) for p in public)
        return Finding(BROKEN, name, f"PUBLIC: Tailscale Funnel puts port {which} on the open "
                                     "internet. Turn it off now: tailscale funnel reset, "
                                     f"then tailscale serve --bg {port}")
    if public is None:
        return Finding(OFF, name, "cannot tell whether Tailscale Funnel makes it public; "
                                  "check with: tailscale funnel status")
    if f":{port}" not in (_run(exe, "serve", "status") or ""):
        return Finding(OFF, name, f"run: tailscale serve --bg {port}")
    phones = paired_phones(env)
    if phones:
        return Finding(WORKS, name, f"{phones} phone(s) paired, through Tailscale")
    if env.get("TRADING_API_TOKEN") or env.get("TRADING_API_TOKEN_FILE"):
        return Finding(WORKS, name, "reachable from your own devices through Tailscale")
    if not env.get("TRADING_API_PUBLIC_URL"):
        return Finding(OFF, name, "run setup.ps1 again to save this laptop's address, then pair")
    return Finding(OFF, name, "ready; now pair the phone: "
                              ".venv\\Scripts\\trading-ai pair --name \"My phone\"")


def check_kill_switch(env: Mapping[str, str]) -> Finding:
    name = "Phone kill switch"
    phones = paired_phones(env, "control")
    if phones:
        return Finding(WORKS, name, f"{phones} paired phone(s) can pause, resume and stop trading")
    if env.get("TRADING_API_CONTROL_TOKEN") or env.get("TRADING_API_CONTROL_TOKEN_FILE"):
        return Finding(WORKS, name, "a control token is set in .env")
    return Finding(OFF, name, "no paired phone can use it; pair one with "
                              "--scopes read,control (see docs\\getting-started.md)")


def paired_phones(env: Mapping[str, str], scope: str = "read") -> int:
    """Phones paired with ``trading-ai pair``, not revoked, holding ``scope``. Reads only."""
    from trading_ai.storage.store import resolve_database_url

    db = health.sqlite_path(resolve_database_url(env.get("TRADING_AI_DATABASE_URL")))
    if db is None or not db.exists():
        return 0
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
            row = con.execute(
                "SELECT count(*) FROM devices WHERE revoked_at IS NULL "
                "AND ',' || scopes || ',' LIKE ?", (f"%,{scope},%",)).fetchone()
    except sqlite3.Error:        # no table yet: nothing has been paired
        return 0
    return int(row[0])


def check_forward_record(env: Mapping[str, str]) -> Finding:
    from trading_ai.storage.store import resolve_database_url

    name = "Forward record"
    db = health.sqlite_path(resolve_database_url(env.get("TRADING_AI_DATABASE_URL")))
    newest = None
    if db is not None and db.exists():
        try:
            with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
                newest = con.execute(
                    "SELECT max(at) FROM audit_log WHERE action = 'forward.day'").fetchone()[0]
        except sqlite3.Error:
            newest = None
    if newest is None:
        return Finding(OFF, name, "no entry yet; the first appears after the next trading day")
    return Finding(WORKS, name, f"last entry written {str(newest)[:10]}")


def check_versions(lock: Path = ROOT / "requirements" / "deploy.lock") -> Finding:
    """Whether the installed libraries are exactly the ones the tests ran with."""
    name = "Library versions"
    wrong, total = [], 0
    pin = re.compile(r"([A-Za-z0-9][\w.-]*)(?:\[[^\]]*\])?==([^\s;\\]+)\s*(?:;([^\\#]+))?")
    for line in lock.read_text(encoding="utf-8").splitlines():
        found = pin.match(line)
        if not found:
            continue
        package, wanted, marker = found.groups()
        if marker and not Marker(marker.strip()).evaluate():
            continue
        total += 1
        try:
            have = metadata.version(package)
        except metadata.PackageNotFoundError:
            have = "missing"
        if have != wanted:
            wrong.append(f"{package} {have}, tested {wanted}")
    if not total:
        return Finding(BROKEN, name, "the list of tested versions is empty")
    if wrong:
        more = f" and {len(wrong) - 3} more" if len(wrong) > 3 else ""
        return Finding(BROKEN, name, f"not as tested: {'; '.join(wrong[:3])}{more}; "
                                     "run setup.ps1 again")
    return Finding(WORKS, name, f"all {total} as tested")


def check_computer(env: Mapping[str, str]) -> list[Finding]:
    report = health.collect(env.get("TRADING_AI_DATABASE_URL"))
    labels = {"disk": "Disk space", "memory": "Memory", "battery": "Power",
              "clock": "Clock", "database": "Records database", "backup": "Backup"}
    findings = []
    for c in report.checks:
        state = {health.OK: WORKS, health.UNKNOWN: OFF}.get(c.status, BROKEN)
        detail = c.detail
        if c.name == "backup" and detail == "no backup yet":
            state, detail = OFF, "the first one is made within an hour of starting"
        findings.append(Finding(state, labels.get(c.name, c.name), detail))
    return findings


def run_checks(env: Mapping[str, str], port: int) -> list[Finding]:
    steps: list[tuple[str, Callable[[], Finding | None]]] = [
        ("Starts by itself", check_task),
        ("Trading engine", lambda: check_engine(port)),
        ("Dashboard", lambda: check_dashboard(env)),
        ("Account", lambda: check_broker(env)),
        ("Price data", lambda: check_prices(env)),
        ("Phone alerts", lambda: check_alerts(env)),
        ("Phone app access", lambda: check_phone_access(env, port)),
        ("Phone kill switch", lambda: check_kill_switch(env)),
        ("Forward record", lambda: check_forward_record(env)),
        ("Library versions", check_versions),
    ]
    findings = []
    for name, step in steps:
        try:
            found = step()
        except Exception as exc:  # noqa: BLE001 - one broken check must not hide the rest
            found = Finding(BROKEN, name, f"the check itself failed ({type(exc).__name__})")
        if found is not None:
            findings.append(found)
    return findings + check_computer(env)


def report(findings: list[Finding]) -> int:
    print()
    for f in findings:
        print(f"  {f.state:<8} {f.what:<18} {f.detail}")
    problems = sum(f.state == BROKEN for f in findings)
    print(f"\n{problems} thing(s) need attention." if problems
          else "\nEverything that is set up is working.")
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Appliance settings and check.")
    parser.add_argument("command", choices=["configure", "check"])
    args = parser.parse_args(argv)
    os.chdir(ROOT)
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(errors="replace")
    if args.command == "configure":
        configure(ROOT / ".env")
        return 0
    env = {**load_env_file(".env", {}), **os.environ}
    for key, value in env.items():
        os.environ.setdefault(key, value)
    apply_file_secrets()
    return report(run_checks(os.environ, int(env.get("TRADING_API_PORT") or 8765)))


if __name__ == "__main__":
    sys.exit(main())
