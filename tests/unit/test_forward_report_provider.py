"""The forward record must use the data feed the engine is set to."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from click.testing import CliRunner

import trading_ai.data
from trading_ai.research.forward import recorder

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "forward_report.py"


def script() -> Any:
    spec = importlib.util.spec_from_file_location("forward_report", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_record_uses_the_chosen_provider(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("TRADING_AI_DATA_PROVIDER", raising=False)   # CI sets synthetic
    chosen = object()
    used: list[Any] = []

    def record_day(_db: Any, provider: Any, *_: Any, **__: Any) -> Any:
        used.append(provider)
        raise recorder.NotRecordedError("already recorded")

    monkeypatch.setattr(trading_ai.data, "default_provider", lambda **_: chosen)
    monkeypatch.setattr(recorder, "record_day", record_day)
    result = CliRunner().invoke(script().cli, ["--db", f"sqlite:///{tmp_path}/f.db", "record"])
    assert result.exit_code == 0 and used == [chosen], result.output


def test_record_refuses_invented_prices(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("TRADING_AI_DATA_PROVIDER", "synthetic")
    result = CliRunner().invoke(script().cli, ["--db", f"sqlite:///{tmp_path}/f.db", "record"])
    assert result.exit_code == 1 and "invented" in result.output, result.output
