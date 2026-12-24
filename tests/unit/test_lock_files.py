"""The checks, the installer and the recording job use different lock files."""

from __future__ import annotations

import re
from pathlib import Path

REQUIREMENTS = Path(__file__).resolve().parents[2] / "requirements"


def _pins(name: str) -> dict[str, set[str]]:
    pins: dict[str, set[str]] = {}
    text = (REQUIREMENTS / f"{name}.lock").read_text(encoding="utf-8")
    for package, version in re.findall(r"^([A-Za-z0-9_.\-]+)==([^\s;\\]+)", text, re.M):
        pins.setdefault(package.lower(), set()).add(version)
    return pins


def test_every_lock_pins_the_versions_the_checks_run() -> None:
    checked = _pins("dev")
    assert "numpy" in checked and "pandas" in checked
    for name in ("base", "api", "alpaca", "deploy", "postgres"):
        differ = {p: (v, checked[p]) for p, v in _pins(name).items()
                  if p in checked and v != checked[p]}
        assert not differ, f"{name}.lock differs from dev.lock: run requirements/update.sh"
