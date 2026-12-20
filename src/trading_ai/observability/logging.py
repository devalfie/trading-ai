"""
trading_ai.observability.logging
================================
Structured logs: one flat JSON object per line, with the ids that tie a line
to a trading cycle, an order or an API request.

    from trading_ai.observability.logging import configure_logging, log_context, new_cycle_id

    configure_logging("INFO", json_logs=True)          # or TRADING_AI_LOG_JSON=1
    with log_context(cycle_id=new_cycle_id()):
        logger.info("cycle start")                     # → {"cycle_id": "cyc-…", …}
        with log_context(order_id=o.order_id, client_id=o.client_id, symbol=o.symbol):
            logger.info("submitted")

Line shape (stable keys first, then any context ids):

    {"ts": "2026-12-20T11:02:03.123456Z", "level": "INFO", "msg": "submitted",
     "logger": "trading_ai.engine.decision_engine", "func": "_submit", "line": 412,
     "cycle_id": "cyc-1f2e…", "order_id": "…", "client_id": "tai-…"}

Exceptions add ``"exc"`` (type and message) and ``"traceback"``. ``loguru``'s own
``serialize=True`` nests everything under ``record``; this flat shape is what
Loki, Vector and ``journalctl -o json`` users can filter on directly.
"""

from __future__ import annotations

import json
import os
import sys
import traceback
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC
from typing import Any, TextIO

from loguru import logger

JSON_ENV = "TRADING_AI_LOG_JSON"

HUMAN_FORMAT = ("<green>{time:HH:mm:ss}</green> | <level>{level: <8}</level> | "
                "<cyan>{name}</cyan> — <level>{message}</level>")

# Ids the engine and API attach with ``log_context``. Others in ``extra`` are
# logged too; these are just the documented ones.
CONTEXT_KEYS = ("cycle_id", "order_id", "client_id", "signal_id", "request_id",
                "book", "symbol", "strategy_id")


def json_enabled(env: dict[str, str] | None = None) -> bool:
    value = (os.environ if env is None else env).get(JSON_ENV, "")
    return value.strip().lower() in ("1", "true", "yes", "on")


def format_record(record: Any) -> str:
    """One loguru record → one JSON line (no trailing newline)."""
    out: dict[str, Any] = {
        "ts": record["time"].astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "level": record["level"].name,
        "msg": record["message"],
        "logger": record["name"],
        "func": record["function"],
        "line": record["line"],
    }
    for key, value in record["extra"].items():
        if key not in out and value is not None:
            out[key] = value
    exc = record["exception"]
    if exc is not None and exc.type is not None:
        out["exc"] = f"{exc.type.__name__}: {exc.value}"
        out["traceback"] = "".join(traceback.format_exception(exc.type, exc.value,
                                                              exc.traceback))
    return json.dumps(out, default=str, ensure_ascii=False)


def json_sink(stream: TextIO) -> Callable[[Any], None]:
    """A loguru sink writing flat JSON lines to ``stream``."""
    def write(message: Any) -> None:
        stream.write(format_record(message.record) + "\n")
        stream.flush()
    return write



def configure_logging(level: str = "WARNING", log_file: str | None = None, *,
                      json_logs: bool | None = None, stream: TextIO | None = None) -> None:
    """
    Replace loguru's handlers. Console: coloured human lines, or flat JSON when
    ``json_logs`` (default: ``TRADING_AI_LOG_JSON``). ``log_file`` always gets
    DEBUG, rotated at 10 MB and kept 7 days, in the same format choice.
    """
    use_json = json_enabled() if json_logs is None else json_logs
    out = stream or sys.stderr
    logger.remove()
    if use_json:
        logger.add(json_sink(out), level=level, format="{message}", colorize=False)
    else:
        logger.add(out, level=level, format=HUMAN_FORMAT,
                   colorize=stream is None and getattr(out, "isatty", lambda: False)())
    if log_file:
        if use_json:
            # A format callable keeps loguru's rotation/retention while writing our shape.
            logger.add(log_file, level="DEBUG", rotation="10 MB", retention="7 days",
                       compression="gz",
                       format=lambda r: format_record(r).replace("{", "{{").replace("}", "}}")
                       + "\n")
        else:
            logger.add(log_file, level="DEBUG", rotation="10 MB", retention="7 days",
                       compression="gz")


@contextmanager
def log_context(**ids: Any) -> Iterator[None]:
    """Attach ids to every log line inside the block (thread- and task-local)."""
    clean = {k: v for k, v in ids.items() if v is not None}
    with logger.contextualize(**clean):
        yield


def new_cycle_id() -> str:
    return f"cyc-{uuid.uuid4().hex[:16]}"


def new_request_id() -> str:
    return f"req-{uuid.uuid4().hex[:16]}"


def install_request_ids(app: Any, header: str = "X-Request-ID") -> None:
    """
    Give every API request a ``request_id`` in its log lines and echo it in a
    response header, so a phone error can be matched to the server log.
    A caller-supplied id is reused only if it is short and plain.
    """
    from fastapi import Request

    @app.middleware("http")
    async def request_id(request: Request, call_next):  # type: ignore[no-untyped-def]
        given = request.headers.get(header, "")
        rid = given if 0 < len(given) <= 64 and given.replace("-", "").isalnum() \
            else new_request_id()
        with logger.contextualize(request_id=rid):
            response = await call_next(request)
        response.headers[header] = rid
        return response
