"""
Update the appliance to the newest tested ``main``, or go back to the version before.

    python deploy/windows/update.py update [--unchecked]
    python deploy/windows/update.py rollback [--restore-database]

An update stops the engine, takes a backup, installs the new version and starts
it. If the new version does not come up healthy, the old one is put back.
Only a version whose automated checks passed on GitHub is installed.
Standard library only: it replaces the packages the rest of the code runs on.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable, MutableMapping
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOCK = "requirements/deploy.lock"       # the exact versions the tests run with
# The whole workflow, not its job names: an installed copy must still understand
# the answer after a job is renamed or added.
CHECKS_URL = ("https://api.github.com/repos/{repo}/actions/workflows/ci.yml/runs"
              "?branch=main&event=push&status=success&per_page=30")


class UpdateError(RuntimeError):
    """Something stopped the update; the message is shown to the owner."""


def _command(args: list[str], cwd: Path) -> str:
    result = subprocess.run(args, cwd=cwd, capture_output=True, text=True,
                            encoding="utf-8", errors="replace")
    if result.returncode != 0:
        tail = (result.stderr or result.stdout).strip()[-800:]
        raise UpdateError(f"{' '.join(args[:3])} failed: {tail}")
    return result.stdout.strip()


def _service(script: str) -> None:
    _command(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
              str(ROOT / "deploy" / "windows" / script)], ROOT)


def _healthy(port: int = 8765, wait: float = 300.0) -> bool:
    """True once the engine answers and is still answering half a minute later."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = f"http://127.0.0.1:{port}/healthz"
    end = time.monotonic() + wait
    while time.monotonic() < end:
        try:
            with opener.open(url, timeout=5):
                pass
            time.sleep(30)
            with opener.open(url, timeout=5):
                return True
        except OSError:
            time.sleep(5)
    return False


def passed_commits(origin: str) -> set[str]:
    """The newest commits on GitHub's ``main`` whose automated checks all passed."""
    found = re.search(r"github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?/?$", origin)
    if not found:
        raise UpdateError(f"{origin} is not on GitHub, so its checks cannot be looked up")
    try:
        with urllib.request.urlopen(CHECKS_URL.format(repo=found[1]), timeout=60) as answer:
            return {str(run["head_sha"]) for run in json.load(answer)["workflow_runs"]}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise UpdateError("GitHub did not say which versions passed their checks "
                          f"({exc}). Nothing was changed; try again later") from None


@dataclass
class Appliance:
    """The parts that touch the machine, so tests can stand in for them."""

    root: Path
    stop: Callable[[], None]
    start: Callable[[], None]
    healthy: Callable[[], bool]
    install: Callable[[], None]
    backup: Callable[[], str | None]
    restore: Callable[[str], None]
    passed: Callable[[], set[str]]

    @property
    def record(self) -> Path:
        return self.root / "data" / "update.json"

    def git(self, *args: str) -> str:
        return _command(["git", *args], self.root)

    def schema(self) -> int:
        text = (self.root / "src/trading_ai/storage/schema.py").read_text(encoding="utf-8")
        found = re.search(r"^SCHEMA_VERSION\s*=\s*(\d+)", text, re.MULTILINE)
        if not found:
            raise UpdateError("cannot read the database version from the code")
        return int(found.group(1))

    def packages_changed(self, old: str, new: str) -> bool:
        """Only then is a reinstall, which needs the network, worth doing."""
        return bool(self.git("diff", "--name-only", old, new, "--",
                             "pyproject.toml", LOCK))

    def stopped_by_owner(self) -> bool:
        return (self.root / "data" / "appliance.stop").exists()


def load_env(path: Path, environ: MutableMapping[str, str]) -> None:
    """``.env`` into ``environ``; variables already set win. The same rules as
    the engine's loader, repeated here because this file is standard library only."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        name, sep, value = line.strip().partition("=")
        name, value = name.strip().removeprefix("export ").strip(), value.strip()
        if not sep or not name or name.startswith("#"):
            continue
        if value[:1] in ("'", '"') and value.find(value[0], 1) != -1:
            value = value[1:value.find(value[0], 1)]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
        environ.setdefault(name, value)


def real_appliance(root: Path = ROOT) -> Appliance:
    load_env(root / ".env", os.environ)     # the port, database and backup folder

    def install() -> None:
        pip = [sys.executable, "-m", "pip", "install", "--quiet"]
        try:            # never fall back to other versions
            _command([*pip, "--require-hashes", "-r", LOCK], root)
        except UpdateError as exc:
            raise UpdateError(f"the tested library versions could not be installed: {exc}"
                              ) from None
        _command([*pip, "--no-deps", "-e", "."], root)

    def backup() -> str | None:
        if not os.environ.get("TRADING_AI_DATABASE_URL") \
                and not (root / "data" / "trading.db").exists():
            return None
        out = _command([sys.executable, "scripts/backup.py", "create"], root)
        for line in out.splitlines():
            if line.startswith("{") and "file" in (row := json.loads(line)):
                return str(row["file"])
        raise UpdateError("the backup did not report its file")

    def restore(path: str) -> None:
        _command([sys.executable, "scripts/backup.py", "restore", path, "--yes"], root)

    port = int(os.environ.get("TRADING_API_PORT") or 8765)
    return Appliance(root, stop=lambda: _service("stop.ps1"), start=lambda: _service("start.ps1"),
                     healthy=lambda: _healthy(port), install=install, backup=backup,
                     restore=restore,
                     passed=lambda: passed_commits(
                         _command(["git", "remote", "get-url", "origin"], root)))


def newest_passed(app: Appliance) -> str:
    """The newest version on origin/main whose checks passed; newer ones wait."""
    waiting = app.git("rev-list", "--first-parent", "HEAD..origin/main").split()
    passed = app.passed()
    for commit in waiting:
        if commit in passed:
            return commit
    raise UpdateError("there is a newer version, but its automated checks have not passed "
                      "(they take about 15 minutes). Nothing was changed; try again later")


def update(app: Appliance, unchecked: bool = False) -> str:
    if app.git("rev-parse", "--abbrev-ref", "HEAD") != "main":
        raise UpdateError("this copy is not on the main branch")
    if app.git("status", "--porcelain", "--untracked-files=no"):
        raise UpdateError("files in this folder were changed by hand; undo that first "
                          "(git status shows which)")
    app.git("fetch", "--quiet", "origin", "main")
    old, new = app.git("rev-parse", "HEAD"), app.git("rev-parse", "origin/main")
    if old == new:
        return "Already up to date."
    if not unchecked:
        new = newest_passed(app)
    keep_stopped = app.stopped_by_owner()
    old_schema = app.schema()
    running = False
    try:                        # whatever happens from here, the engine comes back
        app.stop()
        backup = app.backup()
        app.record.parent.mkdir(parents=True, exist_ok=True)
        app.record.write_text(json.dumps(
            {"previous": old, "schema": old_schema, "backup": backup}), encoding="utf-8")
        app.git("merge", "--ff-only", "--quiet", new)
        try:
            if app.packages_changed(old, new):
                app.install()
            if not keep_stopped:
                app.start()
                running = True
                if not app.healthy():
                    raise UpdateError("the new version did not start properly")
        except Exception as exc:
            running = False
            app.stop()
            try:
                _go_back(app, old, old_schema, backup, restore=app.schema() != old_schema)
            except Exception as again:
                raise UpdateError(f"{exc}. Putting the previous version back also failed: "
                                  f"{again}. Run check.ps1") from None
            raise UpdateError(f"{exc}. The previous version has been put back.") from None
    finally:
        if not running and not keep_stopped:
            app.start()
    return (f"Updated {old[:7]} -> {new[:7]}." +
            (" It is still stopped, as you left it." if keep_stopped else ""))


def _go_back(app: Appliance, commit: str, schema: int, backup: str | None,
             restore: bool) -> None:
    reinstall = app.packages_changed("HEAD", commit)
    app.git("reset", "--keep", "--quiet", commit)
    if restore:       # before install(), which needs the network and may fail
        if backup is None:
            raise UpdateError(f"the database changed to a newer version than {schema} "
                              "and there is no backup to restore")
        app.restore(backup)
    if reinstall:
        app.install()


def rollback(app: Appliance, restore_database: bool = False) -> str:
    try:
        record = json.loads(app.record.read_text(encoding="utf-8"))
        previous, schema, backup = record["previous"], int(record["schema"]), record["backup"]
    except (OSError, ValueError, KeyError):
        raise UpdateError("no earlier update is recorded, so there is nothing to go back to"
                          ) from None
    changed = app.schema() != schema
    if changed and not restore_database:
        raise UpdateError(
            "the last update changed the database format. Going back also restores the "
            "backup taken just before it, so records made since are lost. To accept that, "
            "run rollback.ps1 -RestoreDatabase")
    keep_stopped = app.stopped_by_owner()
    try:
        app.stop()
        _go_back(app, previous, schema, backup, restore=changed)
    finally:
        if not keep_stopped:
            app.start()
    if not keep_stopped and not app.healthy():
        raise UpdateError("went back, but the engine is not answering; run check.ps1")
    app.record.unlink()
    return f"Back on version {previous[:7]}."


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Update or roll back the appliance.")
    parser.add_argument("command", choices=["update", "rollback"])
    parser.add_argument("--restore-database", action="store_true")
    parser.add_argument("--unchecked", action="store_true",
                        help="install the newest version even if its checks have not passed")
    args = parser.parse_args(argv)
    app = real_appliance()
    try:
        if args.command == "update":
            print(update(app, args.unchecked))
        else:
            print(rollback(app, args.restore_database))
    except (UpdateError, OSError, ValueError) as exc:
        print(f"Not done: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
