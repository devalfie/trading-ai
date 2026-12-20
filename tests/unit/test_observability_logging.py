"""Flat JSON log lines with cycle/order/request ids."""

from __future__ import annotations

import io
import json
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from loguru import logger

from trading_ai.observability.logging import (
    configure_logging,
    install_request_ids,
    json_enabled,
    log_context,
    new_cycle_id,
)


@pytest.fixture(autouse=True)
def _restore_logger() -> Iterator[None]:
    yield
    logger.remove()
    logger.add(sys.stderr)      # loguru default, as other tests expect


def _lines(buf: io.StringIO) -> list[dict]:
    return [json.loads(line) for line in buf.getvalue().splitlines() if line]


def test_json_lines_carry_context_ids() -> None:
    buf = io.StringIO()
    configure_logging("INFO", json_logs=True, stream=buf)
    cid = new_cycle_id()
    with log_context(cycle_id=cid, book="paper:main"):
        logger.info("cycle start")
        with log_context(order_id="o-1", client_id="tai-1", symbol=None):
            logger.warning('submitted "AAPL" {braces}')
    logger.debug("hidden")
    logger.info("after")
    first, second, third = _lines(buf)
    assert first["msg"] == "cycle start" and first["level"] == "INFO"
    assert first["cycle_id"] == cid and first["book"] == "paper:main"
    assert first["ts"].endswith("Z") and "logger" in first and "line" in first
    assert second["order_id"] == "o-1" and second["cycle_id"] == cid
    assert second["msg"] == 'submitted "AAPL" {braces}'
    assert "symbol" not in second       # None ids are dropped
    assert "cycle_id" not in third      # context ends with the block


def test_exceptions_are_one_line_with_traceback() -> None:
    buf = io.StringIO()
    configure_logging("INFO", json_logs=True, stream=buf)
    try:
        raise ValueError("bad price")
    except ValueError:
        logger.exception("cycle failed")
    (line,) = _lines(buf)
    assert line["exc"] == "ValueError: bad price"
    assert "Traceback" in line["traceback"]
    assert buf.getvalue().count("\n") == 1


def test_json_log_file_rotation_sink(tmp_path: Path) -> None:
    buf = io.StringIO()
    log_file = tmp_path / "engine.log"
    configure_logging("WARNING", str(log_file), json_logs=True, stream=buf)
    with log_context(cycle_id="cyc-x"):
        logger.debug("file only {not a field}")
    logger.complete()
    rows = [json.loads(x) for x in log_file.read_text().splitlines()]
    assert rows[-1]["msg"] == "file only {not a field}" and rows[-1]["cycle_id"] == "cyc-x"
    assert buf.getvalue() == ""         # console level is WARNING


def test_human_format_by_default() -> None:
    buf = io.StringIO()
    configure_logging("INFO", json_logs=False, stream=buf)
    logger.info("hello")
    assert "hello" in buf.getvalue() and not buf.getvalue().startswith("{")


def test_env_switch() -> None:
    assert json_enabled({"TRADING_AI_LOG_JSON": "1"})
    assert json_enabled({"TRADING_AI_LOG_JSON": "true"})
    assert not json_enabled({"TRADING_AI_LOG_JSON": "0"})
    assert not json_enabled({})


def test_request_ids() -> None:
    buf = io.StringIO()
    configure_logging("INFO", json_logs=True, stream=buf)
    app = FastAPI()

    @app.get("/x")
    def x() -> dict[str, bool]:
        logger.info("handling")
        return {"ok": True}

    install_request_ids(app)
    c = TestClient(app, client=("127.0.0.1", 1))
    r = c.get("/x")
    rid = r.headers["X-Request-ID"]
    assert rid.startswith("req-")
    assert _lines(buf)[-1]["request_id"] == rid
    assert c.get("/x", headers={"X-Request-ID": "phone-42"}).headers["X-Request-ID"] == "phone-42"
    bad = c.get("/x", headers={"X-Request-ID": "x" * 100}).headers["X-Request-ID"]
    assert bad.startswith("req-")
    assert c.get("/x", headers={"X-Request-ID": "a b\nc"}).headers["X-Request-ID"].startswith("req-")
