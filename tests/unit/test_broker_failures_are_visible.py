"""A broker that can't be reached must leave a trace and a failing exit code."""

from __future__ import annotations

from typing import Any

import pytest
from click.testing import CliRunner
from loguru import logger

from tests.unit.test_reconciliation import _paper
from trading_ai.brokers.alpaca import AlpacaBroker
from trading_ai.engine.reconciliation import Reconciler
from trading_ai.main import cli


@pytest.fixture()
def logged() -> Any:
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(f"{m.record['level'].name} {m.record['message']}"),
                      level="INFO")
    yield lines
    logger.remove(sink)


def test_engine_that_cannot_connect_logs_why_and_fails(monkeypatch, tmp_path) -> None:
    def offline(self: Any) -> None:
        raise ConnectionError("no network")

    monkeypatch.setattr(AlpacaBroker, "__init__", lambda self, **_: None)
    monkeypatch.setattr(AlpacaBroker, "connect", offline)
    monkeypatch.setenv("TRADING_AI_DATABASE_URL", f"sqlite:///{tmp_path}/t.db")
    log = tmp_path / "engine.log"
    result = CliRunner().invoke(cli, ["--log-file", str(log), "run", "--broker", "alpaca",
                                      "--symbols", "AAPL"])
    assert result.exit_code == 1, result.output
    text = log.read_text(encoding="utf-8")
    assert "Broker connection failed: no network" in text


def test_lost_broker_is_logged_once_then_its_return(logged: list[str]) -> None:
    broker = _paper()
    rec = Reconciler(broker, expected=dict)
    good = broker.get_positions

    def down() -> Any:
        raise ConnectionError("unplugged")

    broker.get_positions = down                       # type: ignore[method-assign]
    for _ in range(3):
        rec.check()
    broker.get_positions = good                       # type: ignore[method-assign]
    rec.check()
    rec.check()

    warnings = [ln for ln in logged if ln.startswith("WARNING")]
    assert len(warnings) == 1 and "unplugged" in warnings[0]
    assert sum("can be read again" in ln for ln in logged) == 1
