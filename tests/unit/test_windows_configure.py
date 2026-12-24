"""Guided settings and the plain-words check."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from collections.abc import Iterator
from importlib import metadata
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "appliance_configure", ROOT / "deploy" / "windows" / "configure.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module      # dataclass needs it
    spec.loader.exec_module(module)
    return module


cfg = _load()


def answers(*values: str) -> object:
    queue: Iterator[str] = iter(values)
    return lambda prompt: next(queue)


def account(key: str, secret: str) -> dict[str, object]:
    if secret != "good-secret":
        raise PermissionError
    return {"equity": "100000"}


def test_set_env_keeps_the_rest_and_the_file_itself(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("# mine\nA=1\nexport B=old\nB=older\n", encoding="utf-8")
    before = os.stat(env).st_ino
    cfg.set_env(env, {"B": "new", "C": "3"})
    assert env.read_text(encoding="utf-8") == "# mine\nA=1\nB=new\nC=3\n"
    assert os.stat(env).st_ino == before      # replacing it would lose its access rules


def test_live_keys_are_refused_and_never_sent(tmp_path: Path) -> None:
    sent: list[str] = []

    def spy(key: str, secret: str) -> dict[str, object]:
        sent.append(key)
        return account(key, secret)

    env = tmp_path / ".env"
    assert not cfg.ask_alpaca(env, answers(), answers("AKLIVEKEY", ""), spy)
    assert not sent and not env.exists()


def test_wrong_secret_asks_again_then_saves(tmp_path: Path,
                                            capsys: pytest.CaptureFixture[str]) -> None:
    env = tmp_path / ".env"
    typed = answers("PKTEST", "bad-secret", "PKTEST", "good-secret")
    assert cfg.ask_alpaca(env, answers(), typed, account)
    text = env.read_text(encoding="utf-8")
    assert "ALPACA_SECRET_KEY=good-secret" in text and "TRADING_AI_BROKER=alpaca" in text
    assert f"ALPACA_BASE_URL={cfg.PAPER_URL}" in text
    assert "good-secret" not in capsys.readouterr().out      # secrets are never echoed


def test_unreachable_alpaca_saves_only_if_asked(tmp_path: Path) -> None:
    def offline(key: str, secret: str) -> dict[str, object]:
        raise TimeoutError

    env = tmp_path / ".env"
    assert not cfg.ask_alpaca(env, answers("n"), answers("PKX", "s", ""), offline)
    assert not env.exists()
    assert cfg.ask_alpaca(env, answers("y"), answers("PKX", "s"), offline)


def test_alert_topic_is_long_random_and_accepted_by_ntfy(tmp_path: Path) -> None:
    from trading_ai.notify.ntfy import NtfyNotifier

    env = tmp_path / ".env"
    sent: list[str] = []
    cfg.ask_alerts(env, "", answers("", "y"), lambda topic: sent.append(topic) or True)
    topic = env.read_text(encoding="utf-8").strip().split("=", 1)[1]
    assert sent == [topic]
    NtfyNotifier(topic)          # long enough for the public server
    other = tmp_path / "other.env"
    cfg.ask_alerts(other, "", answers("skip"), lambda topic: pytest.fail("sent"))
    assert not other.exists()


def test_extra_settings_are_asked_only_once_the_engine_knows_them(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = tmp_path / ".env"
    monkeypatch.setattr(cfg, "BY_NAME", {})
    cfg.ask_extras(env, {}, answers())              # nothing is asked
    monkeypatch.setattr(cfg, "BY_NAME", {"TRADING_AI_BACKUP_COPY_DIR": None})
    cfg.ask_extras(env, {}, answers('"E:\\backups"'))
    assert env.read_text(encoding="utf-8") == "TRADING_AI_BACKUP_COPY_DIR=E:\\backups\n"


def test_check_reports_each_part_in_plain_words(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cfg.shutil, "which", lambda name: None)
    monkeypatch.setattr(cfg.health, "ntp_offset", lambda server: 0.0)
    findings = cfg.run_checks({"TRADING_AI_DATA_PROVIDER": "synthetic"}, port=1)
    by_name = {f.what: f for f in findings}
    assert by_name["Trading engine"].state == cfg.BROKEN
    assert by_name["Price data"].state == cfg.BROKEN
    assert by_name["Phone alerts"].state == cfg.OFF
    assert by_name["Phone app access"].state == cfg.OFF
    assert by_name["Forward record"].state == cfg.OFF
    assert cfg.report(findings) == 1
    assert "need attention" in capsys.readouterr().out


def test_one_failing_check_does_not_hide_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(env: object) -> None:
        raise RuntimeError

    monkeypatch.setattr(cfg, "check_alerts", boom)
    monkeypatch.setattr(cfg, "check_prices", boom)
    monkeypatch.setattr(cfg, "check_computer", lambda env: [])
    names = {f.what for f in cfg.run_checks({}, port=1)}
    assert {"Phone alerts", "Price data", "Forward record"} <= names


def test_refused_keys_show_as_a_problem() -> None:
    env = {"TRADING_AI_BROKER": "alpaca", "ALPACA_API_KEY": "PK", "ALPACA_SECRET_KEY": "x"}
    assert cfg.check_broker(env, account).state == cfg.BROKEN
    assert cfg.check_broker({}, account).state == cfg.WORKS


def test_dashboard_gets_a_password_the_owner_can_read(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env = tmp_path / ".env"
    password = cfg.ensure_dashboard_password(env, "")
    assert len(password) >= 12
    assert f"TRADING_DASHBOARD_PASSWORD={password}" in env.read_text(encoding="utf-8")
    assert password in capsys.readouterr().out
    # A second run keeps it.
    assert cfg.ensure_dashboard_password(env, password) == password
    assert env.read_text(encoding="utf-8").count("TRADING_DASHBOARD_PASSWORD") == 1


def test_the_phone_address_is_saved_once(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    assert cfg.ensure_public_url(env, "", lambda: None) is None and not env.exists()
    url = "https://laptop.tail1234.ts.net"
    assert cfg.ensure_public_url(env, "", lambda: url) == url
    assert env.read_text(encoding="utf-8") == f"TRADING_API_PUBLIC_URL={url}\n"
    assert cfg.ensure_public_url(env, "https://mine.ts.net", lambda: url) == "https://mine.ts.net"


def test_paired_phones_are_counted(tmp_path: Path) -> None:
    from trading_ai.api.devices import DeviceRegistry
    from trading_ai.storage import TradingStore

    db = f"sqlite:///{(tmp_path / 't.db').as_posix()}"
    env = {"TRADING_AI_DATABASE_URL": db}
    assert cfg.paired_phones(env) == 0                 # no database yet
    store = TradingStore(db)
    registry = DeviceRegistry(store.engine)
    code = registry.create_pairing_code("Phone", frozenset({"read"}))
    assert cfg.paired_phones(env) == 0                 # a code is not a phone
    device, _token = registry.redeem(code.code)
    assert cfg.paired_phones(env) == 1
    assert cfg.paired_phones(env, "control") == 0       # this one can only look
    assert cfg.check_kill_switch(env).state == cfg.OFF
    other = registry.create_pairing_code("Boss", frozenset({"read", "control"}))
    boss, _token = registry.redeem(other.code)
    assert cfg.check_kill_switch(env).state == cfg.WORKS
    registry.revoke(boss.device_id)
    assert cfg.check_kill_switch(env).state == cfg.OFF
    registry.revoke(device.device_id)
    assert cfg.paired_phones(env) == 0
    store.engine.dispose()


def _serve(proxy="http://127.0.0.1:8765", funnel=True, foreground=False):
    name = "laptop.tail1234.ts.net:443"
    config = {"TCP": {"443": {"HTTPS": True}},
              "Web": {name: {"Handlers": {"/": {"Proxy": proxy}}}}}
    if funnel:
        config["AllowFunnel"] = {name: True}
    return json.dumps({"Foreground": {"abc": config}} if foreground else config)


@pytest.mark.parametrize(("serve", "found"), [
    (_serve(funnel=False), []),
    (_serve(), [8765]),
    (_serve("localhost:8050"), [8050]),
    (_serve("8765", foreground=True), [8765]),
    (_serve("http://127.0.0.1:3000"), []),
    (json.dumps({"TCP": {"443": {"TCPForward": "127.0.0.1:8765"}},
                 "AllowFunnel": {"laptop.tail1234.ts.net:443": True}}), [8765]),
    ("{}", []),
    ("No serve config", None),
    ("[1]", None),
    (None, None),
])
def test_funnel_is_read_from_the_serve_config(serve, found):
    assert cfg.funnel_ports(serve, (8765, 8050)) == found


@pytest.mark.parametrize(("serve", "state", "words"), [
    (_serve(), cfg.BROKEN, "PUBLIC"),
    (None, cfg.OFF, "cannot tell"),
    (_serve(funnel=False), cfg.WORKS, "through Tailscale"),
])
def test_phone_access_never_calls_a_funnel_private(monkeypatch, serve, state, words):
    def run(*command):
        if command[1:] == ("status", "--json"):
            return '{"BackendState": "Running"}'
        if command[1:] == ("serve", "status", "--json"):
            return serve
        return "https://laptop.tail1234.ts.net\\n|-- / proxy http://127.0.0.1:8765"

    monkeypatch.setattr(cfg.shutil, "which", lambda _name: "tailscale")
    monkeypatch.setattr(cfg, "_run", run)
    monkeypatch.setattr(cfg, "paired_phones", lambda *_: 1)
    finding = cfg.check_phone_access({}, 8765)
    assert finding.state == state and words in finding.detail


def test_versions_other_than_the_tested_ones_are_reported(tmp_path: Path) -> None:
    lock = tmp_path / "deploy.lock"
    have = metadata.version("pytest")
    lock.write_text(f"pytest=={have} \\\n    --hash=sha256:00\n"
                    "not-for-here==1.0 ; python_version < '3.0' \\\n", encoding="utf-8")
    assert cfg.check_versions(lock).state == cfg.WORKS
    lock.write_text("pytest==0.0.1 \\\nnot-installed-anywhere==1.0 \\\n", encoding="utf-8")
    found = cfg.check_versions(lock)
    assert found.state == cfg.BROKEN
    assert f"pytest {have}, tested 0.0.1" in found.detail and "missing" in found.detail


def test_laptop_versions_are_the_tested_ones() -> None:
    """The installer uses deploy.lock and the tests dev.lock: they must agree."""
    def pins(name: str) -> dict[str, str]:
        text = (cfg.ROOT / "requirements" / name).read_text(encoding="utf-8")
        return dict(re.findall(r"^([a-zA-Z0-9][\w.-]*)(?:\[[^\]]*\])?==([^\s;\\]+)", text,
                               re.MULTILINE))

    laptop, tested = pins("deploy.lock"), pins("dev.lock")
    assert len(laptop) > 50
    assert {k: v for k, v in laptop.items() if k in tested and tested[k] != v} == {}
