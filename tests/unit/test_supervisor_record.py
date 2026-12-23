import importlib.util
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "appliance_supervisor", ROOT / "deploy" / "windows" / "supervisor.py")
assert spec and spec.loader
supervisor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(supervisor)


def test_records_the_engine_symbols_at_most_hourly(monkeypatch):
    commands = []

    def run(cmd, **_):
        commands.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, "Not recorded: too early", "")

    monkeypatch.setattr(supervisor.subprocess, "run", run)
    monkeypatch.setenv("TRADING_AI_SYMBOLS", "SPY,QQQ")
    monkeypatch.delenv("TRADING_AI_DATA_PROVIDER", raising=False)
    sup = supervisor.Supervisor()

    assert sup.record_forward() is False
    assert commands[0][-3:] == ["record", "--symbols", "SPY,QQQ"]
    assert sup.record_due(10_000.0)
    sup._last_record_try = 10_000.0
    assert not sup.record_due(10_060.0)
    assert sup.record_due(13_600.0)
    monkeypatch.setenv("TRADING_AI_DATA_PROVIDER", "synthetic")
    assert not sup.record_due(13_600.0)


def test_market_scan_runs_once_per_session_and_retries_until_finished(monkeypatch):
    codes = [1, 0]

    def run(cmd, **_):
        return subprocess.CompletedProcess(cmd, codes.pop(0), "", "")

    monkeypatch.setattr(supervisor.subprocess, "run", run)
    monkeypatch.delenv("TRADING_AI_DATA_PROVIDER", raising=False)
    sup = supervisor.Supervisor()

    assert sup.scan_market() is False
    assert sup.scan_due(10_000.0)
    assert sup.scan_market() is True
    assert not sup.scan_due(20_000.0)   # this session is done


def test_a_written_record_leaves_a_report_to_read(monkeypatch):
    commands = []

    def run(cmd, **_):
        commands.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "Recorded", "")

    monkeypatch.setattr(supervisor.subprocess, "run", run)
    assert supervisor.Supervisor().record_forward() is True
    assert commands[1][-3:-1] == ["report", "--out"]
    assert commands[1][-1].endswith("forward_report.md")
