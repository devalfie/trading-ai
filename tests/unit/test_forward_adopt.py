"""A new laptop starts from the record kept on GitHub, never over its own."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from trading_ai.research.forward import adopt, recorder
from trading_ai.storage.store import TradingStore

SEED = Path(__file__).resolve().parents[2] / "deploy" / "forward" / "seed.db"


def test_an_empty_laptop_gets_the_record_and_the_engine_can_use_it(tmp_path: Path) -> None:
    target = tmp_path / "data" / "trading.db"
    assert "1 day" in adopt.adopt(target, SEED.read_bytes)
    assert len(recorder.load_records(TradingStore(f"sqlite:///{target.as_posix()}").engine)) == 1
    assert sorted(p.name for p in target.parent.iterdir())[0] == "trading.db"


def test_an_existing_database_is_left_alone(tmp_path: Path) -> None:
    target = tmp_path / "trading.db"
    target.write_bytes(b"mine")
    adopt.adopt(target, lambda: pytest.fail("must not download"))
    assert target.read_bytes() == b"mine"


@pytest.mark.parametrize("damage", [
    "UPDATE audit_log SET detail = '{}'",
    "UPDATE audit_log SET action = 'governance.approve'",
    "CREATE TABLE devices (id INTEGER); INSERT INTO devices VALUES (1)",
    "CREATE TRIGGER t AFTER INSERT ON audit_log BEGIN DELETE FROM audit_log; END",
    "DELETE FROM audit_log",
    None,
])
def test_anything_but_a_sound_record_is_refused(tmp_path: Path, damage: str | None) -> None:
    source = tmp_path / "source.db"
    if damage is None:
        source.write_bytes(b"<html>404</html>")
    else:
        source.write_bytes(SEED.read_bytes())
        db = sqlite3.connect(source)
        db.executescript(damage)
        db.commit()
        db.close()
    target = tmp_path / "data" / "trading.db"
    with pytest.raises(adopt.NotAdoptedError):
        adopt.adopt(target, source.read_bytes)
    assert not list(target.parent.iterdir())


def test_setup_holds_the_engine_until_the_record_is_across() -> None:
    """The task's repeating trigger must not let the engine make a database first."""
    windows = SEED.parents[1] / "windows"
    install = (windows / "install.ps1").read_text(encoding="utf-8")
    hold = install.index('"data\\appliance.stop"')
    assert "$NoStart -and -not (Test-Path" in install[:hold]
    assert hold < install.index("Register-ScheduledTask")
    setup = (windows / "setup.ps1").read_text(encoding="utf-8")
    assert "NoStart = $true" in setup
    assert setup.index("forward_report.py") < setup.index('"start.ps1"')
    assert "appliance.stop" in (windows / "start.ps1").read_text(encoding="utf-8")
