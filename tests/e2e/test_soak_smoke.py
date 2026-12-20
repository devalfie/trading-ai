"""Keep scripts/soak.py working: a short run must pass and write its report."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_short_soak_run_passes(tmp_path: Path) -> None:
    out = tmp_path / "soak.json"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "soak.py"), "--cycles", "60",
         "--restart-every", "20", "--shock-prob", "0.2", "--p-deposit", "0.1",
         "--p-withdraw", "0.05", "--p-pause", "0.05", "--p-kill", "0.02",
         "--db", str(tmp_path / "soak.db"), "--json", str(out)],
        capture_output=True, text=True, timeout=300, cwd=tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    report = json.loads(out.read_text())
    assert report["ok"] and report["cycles"] == 60 and report["restarts"] == 2
    assert report["orders"] > 0 and report["violations"] == {}
