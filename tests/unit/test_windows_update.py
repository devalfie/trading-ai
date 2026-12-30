"""Update and rollback, against real git repositories and a pretend machine."""

from __future__ import annotations

import importlib.util
import io
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "appliance_update", ROOT / "deploy" / "windows" / "update.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


up = _load()
SCHEMA = "src/trading_ai/storage/schema.py"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           "-c", "commit.gpgsign=false", *args], cwd=cwd, check=True,
                          capture_output=True, text=True, encoding="utf-8").stdout.strip()


def release(origin: Path, version: str, schema: int = 8, packages: bool = True) -> str:
    if packages:            # this version needs a reinstall
        (origin / "pyproject.toml").write_text(f"# {version}\n", encoding="utf-8")
    (origin / SCHEMA).parent.mkdir(parents=True, exist_ok=True)
    (origin / SCHEMA).write_text(f"SCHEMA_VERSION = {schema}\n", encoding="utf-8")
    (origin / "VERSION").write_text(version, encoding="utf-8")
    git(origin, "add", "-A")
    git(origin, "commit", "-qm", version)
    return git(origin, "rev-parse", "HEAD")


class Machine:
    def __init__(self, tmp_path: Path, bad_version: str = "") -> None:
        self.origin = tmp_path / "origin"
        self.origin.mkdir()
        git(self.origin, "init", "-q", "-b", "main")
        (self.origin / ".gitignore").write_text("data/\n", encoding="utf-8")
        self.first = release(self.origin, "v1")
        self.root = tmp_path / "laptop"
        git(tmp_path, "clone", "-q", str(self.origin), str(self.root))
        self.bad_version = bad_version
        self.events: list[str] = []
        self.app = up.Appliance(
            self.root, stop=lambda: self.events.append("stop"),
            start=lambda: self.events.append("start"),
            healthy=lambda: self.version() != self.bad_version,
            install=lambda: self.events.append(f"install {self.version()}"),
            backup=lambda: "data/backups/before.sqlite.gz",
            restore=lambda path: self.events.append(f"restore {path}"),
            passed=lambda: set(git(self.origin, "rev-list", "main").split()))

    def version(self) -> str:
        return (self.root / "VERSION").read_text(encoding="utf-8")


def test_update_then_rollback(tmp_path: Path) -> None:
    m = Machine(tmp_path)
    assert up.update(m.app) == "Already up to date." and not m.events
    release(m.origin, "v2")
    assert up.update(m.app).startswith("Updated")
    assert m.events == ["stop", "install v2", "start"] and m.version() == "v2"
    m.events.clear()
    assert up.rollback(m.app).startswith("Back on version")
    assert m.events == ["stop", "install v1", "start"] and m.version() == "v1"
    with pytest.raises(up.UpdateError, match="nothing to go back to"):
        up.rollback(m.app)
    assert up.update(m.app).startswith("Updated")      # forward again afterwards


def test_a_version_that_does_not_start_is_undone(tmp_path: Path) -> None:
    m = Machine(tmp_path, bad_version="v2")
    release(m.origin, "v2")
    with pytest.raises(up.UpdateError, match="previous version has been put back"):
        up.update(m.app)
    assert m.version() == "v1" and m.events[-1] == "start"
    assert not any(e.startswith("restore") for e in m.events)


def test_undoing_a_database_change_restores_the_backup(tmp_path: Path) -> None:
    m = Machine(tmp_path, bad_version="v2")
    release(m.origin, "v2", schema=9)
    with pytest.raises(up.UpdateError):
        up.update(m.app)
    assert "restore data/backups/before.sqlite.gz" in m.events and m.version() == "v1"


def test_rollback_over_a_database_change_needs_consent(tmp_path: Path) -> None:
    m = Machine(tmp_path)
    release(m.origin, "v2", schema=9)
    up.update(m.app)
    m.events.clear()
    with pytest.raises(up.UpdateError, match="RestoreDatabase"):
        up.rollback(m.app)
    assert m.version() == "v2" and not m.events
    up.rollback(m.app, restore_database=True)
    assert m.version() == "v1" and "restore data/backups/before.sqlite.gz" in m.events


def test_an_engine_stopped_by_the_owner_stays_stopped(tmp_path: Path) -> None:
    m = Machine(tmp_path)
    (m.root / "data").mkdir()
    (m.root / "data" / "appliance.stop").write_text("", encoding="utf-8")
    release(m.origin, "v2")
    assert "still stopped" in up.update(m.app)
    assert "start" not in m.events


def test_hand_edits_and_failed_backups_change_nothing(tmp_path: Path) -> None:
    m = Machine(tmp_path)
    release(m.origin, "v2")
    (m.root / "VERSION").write_text("edited", encoding="utf-8")
    with pytest.raises(up.UpdateError, match="changed by hand"):
        up.update(m.app)
    assert not m.events
    git(m.root, "checkout", "-q", "VERSION")

    def no_backup() -> None:
        raise up.UpdateError("disk full")

    m.app.backup = no_backup
    with pytest.raises(up.UpdateError, match="disk full"):
        up.update(m.app)
    assert m.events == ["stop", "start"] and m.version() == "v1"


def test_engine_comes_back_when_putting_the_old_version_back_fails(tmp_path: Path) -> None:
    m = Machine(tmp_path)
    release(m.origin, "v2", schema=9)

    def offline() -> None:
        raise up.UpdateError("pip: network is down")

    m.app.install = offline
    with pytest.raises(up.UpdateError, match="also failed"):
        up.update(m.app)
    assert m.events[-1] == "start" and m.version() == "v1"
    assert "restore data/backups/before.sqlite.gz" in m.events   # before the install


def test_code_only_update_and_rollback_need_no_reinstall(tmp_path: Path) -> None:
    """A reinstall needs the network, so none is run when the packages are the same."""
    m = Machine(tmp_path)
    release(m.origin, "v2", packages=False)
    assert up.update(m.app).startswith("Updated")
    assert up.rollback(m.app).startswith("Back on version")
    assert m.events == ["stop", "start", "stop", "start"] and m.version() == "v1"


@pytest.mark.parametrize("error", [OSError("disk"), ValueError("bad backup output")])
def test_engine_comes_back_after_an_unexpected_error(tmp_path: Path, error: Exception) -> None:
    m = Machine(tmp_path)
    release(m.origin, "v2")

    def broken() -> None:
        raise error

    m.app.backup = broken
    with pytest.raises(type(error)):
        up.update(m.app)
    assert m.events == ["stop", "start"] and m.version() == "v1"


def test_settings_come_from_dotenv_and_the_environment_wins(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text('# c\nexport TRADING_API_PORT=9000 # mine\nTRADING_AI_BACKUP_DIR="E:\\b"\nA=1\n',
                   encoding="utf-8-sig")
    environ = {"A": "set"}
    up.load_env(env, environ)
    assert environ == {"A": "set", "TRADING_API_PORT": "9000", "TRADING_AI_BACKUP_DIR": "E:\\b"}


def test_a_new_lock_file_means_reinstalling(tmp_path: Path) -> None:
    m = Machine(tmp_path)
    (m.origin / "requirements").mkdir()
    (m.origin / up.LOCK).write_text("pandas==2.0\n", encoding="utf-8")
    release(m.origin, "v2", packages=False)
    up.update(m.app)
    assert m.events == ["stop", "install v2", "start"]


def test_only_the_locked_versions_are_ever_installed(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[list[str]] = []

    def refuse(args: list[str], cwd: Path) -> str:
        ran.append(args)
        raise up.UpdateError("pip: no network")

    monkeypatch.setattr(up, "_command", refuse)
    with pytest.raises(up.UpdateError, match="tested library versions could not be installed"):
        up.real_appliance(tmp_path).install()
    assert len(ran) == 1 and "--require-hashes" in ran[0]


def test_a_version_waits_until_its_checks_have_passed(tmp_path: Path) -> None:
    m = Machine(tmp_path)
    release(m.origin, "v2")
    m.app.passed = lambda: {m.first}
    with pytest.raises(up.UpdateError, match="have not passed"):
        up.update(m.app)
    assert not m.events and m.version() == "v1"
    assert up.update(m.app, unchecked=True).startswith("Updated") and m.version() == "v2"


def test_the_newest_version_that_passed_is_chosen(tmp_path: Path) -> None:
    m = Machine(tmp_path)
    second, third = release(m.origin, "v2"), release(m.origin, "v3")
    release(m.origin, "v4")
    m.app.passed = lambda: {m.first, second, third}
    assert third[:7] in up.update(m.app)
    assert m.version() == "v3" and "install v3" in m.events


def test_no_answer_about_the_checks_changes_nothing(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    m = Machine(tmp_path)
    release(m.origin, "v2")

    def offline(url: str, timeout: float) -> object:
        raise OSError("no network")

    monkeypatch.setattr(up.urllib.request, "urlopen", offline)
    m.app.passed = lambda: up.passed_commits("https://github.com/devalfie/trading-ai")
    with pytest.raises(up.UpdateError, match="did not say"):
        up.update(m.app)
    assert not m.events and m.version() == "v1"


@pytest.mark.parametrize("origin", ["https://github.com/o/r", "https://github.com/o/r.git",
                                    "git@github.com:o/r.git"])
def test_the_checks_are_looked_up_for_this_repository(
        origin: str, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    def answer(url: str, timeout: float) -> io.BytesIO:
        asked.append(url)
        return io.BytesIO(b'{"workflow_runs": [{"head_sha": "abc"}]}')

    monkeypatch.setattr(up.urllib.request, "urlopen", answer)
    assert up.passed_commits(origin) == {"abc"}
    assert "/repos/o/r/actions/workflows/ci.yml/" in asked[0] and "status=success" in asked[0]


def test_a_copy_that_is_not_from_github_is_refused() -> None:
    with pytest.raises(up.UpdateError, match="not on GitHub"):
        up.passed_commits(r"C:\somewhere\origin.git")
