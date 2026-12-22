"""The real supervisor runs the real engine, then a stop request ends both cleanly."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("psutil")
ROOT = Path(__file__).resolve().parents[2]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_supervisor_runs_and_stops_the_engine(tmp_path: Path) -> None:
    # The supervisor works from the repository it lives in, so give it a scratch one.
    for name in ("deploy/windows", "scripts", "config"):
        shutil.copytree(ROOT / name, tmp_path / name)
    port = _free_port()
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("TRADING_", "ALPACA_", "DASHBOARD_"))}
    env.update(TRADING_AI_DATA_PROVIDER="synthetic", TRADING_AI_SYMBOLS="AAPL",
               PYTHONPATH=str(ROOT / "src"), PYTHONUTF8="1")
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP
    log = tmp_path / "logs" / "appliance.log"
    proc = subprocess.Popen(
        [sys.executable, str(tmp_path / "deploy/windows/supervisor.py"), "--no-dashboard",
         "--api-port", str(port), "--probe-every", "1"],
        env=env, cwd=tmp_path, creationflags=flags)

    def diagnostics() -> str:
        return "\n".join(p.read_text(encoding="utf-8", errors="replace")[-4000:]
                         for p in (tmp_path / "logs").glob("*.log"))

    try:
        import urllib.request

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        deadline = time.monotonic() + 120
        while True:
            assert proc.poll() is None, diagnostics()
            try:
                with opener.open(f"http://127.0.0.1:{port}/healthz", timeout=2) as resp:
                    assert resp.status == 200
                break
            except OSError:
                assert time.monotonic() < deadline, diagnostics()
                time.sleep(1)
        (tmp_path / "data" / "appliance.stop").write_text("test", encoding="utf-8")
        assert proc.wait(90) == 0, diagnostics()
    finally:
        if proc.poll() is None:
            import psutil

            for child in psutil.Process(proc.pid).children(recursive=True):
                child.kill()
            proc.kill()
    text = log.read_text(encoding="utf-8")
    assert "Engine stopped (exit 0)" in text, diagnostics()   # clean, not killed
    assert not (tmp_path / "data" / "engine.pid").exists()
