"""A stop from the supervisor must exit 0 even while the engine is starting."""

from __future__ import annotations

import importlib.util
import signal
from pathlib import Path

import click
import pytest

ENTRY = Path(__file__).resolve().parents[2] / "deploy" / "windows" / "engine_entry.py"


@pytest.fixture()
def entry():
    spec = importlib.util.spec_from_file_location("engine_entry", ENTRY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_stop_during_startup_exits_cleanly(entry) -> None:
    @click.command()
    def starting() -> None:
        entry._interrupt(signal.SIGINT, None)

    with pytest.raises(SystemExit) as stopped:
        entry.run(lambda: starting.main([]))
    assert stopped.value.code == 0


def test_failure_without_a_stop_keeps_its_exit_code(entry) -> None:
    def failing() -> None:
        raise SystemExit(75)

    with pytest.raises(SystemExit) as stopped:
        entry.run(failing)
    assert stopped.value.code == 75
