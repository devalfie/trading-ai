"""
Runs the normal ``trading-ai`` CLI, with one addition for Windows: a
CTRL_BREAK from the supervisor is turned into KeyboardInterrupt, the engine's
clean-shutdown path (history closed, lease released, positions kept).

A stop that arrives while the engine is still starting is outside that path;
Click reports it as "Aborted!" with exit code 1. It was asked for, so it is
reported to the supervisor as a clean stop.
"""

from __future__ import annotations

import signal
from collections.abc import Callable


_stop_requested = False


def _interrupt(signum: int, frame: object) -> None:
    global _stop_requested
    _stop_requested = True
    raise KeyboardInterrupt


def run(cli: Callable[[], object]) -> None:
    try:
        cli()
    except (KeyboardInterrupt, SystemExit):
        if _stop_requested:
            raise SystemExit(0) from None
        raise


if __name__ == "__main__":
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _interrupt)
    from trading_ai.main import cli

    run(cli)
