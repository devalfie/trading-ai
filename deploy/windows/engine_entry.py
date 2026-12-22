"""
Runs the normal ``trading-ai`` CLI, with one addition for Windows: a
CTRL_BREAK from the supervisor is turned into KeyboardInterrupt, the engine's
clean-shutdown path (history closed, lease released, positions kept).
"""

from __future__ import annotations

import signal


def _interrupt(signum: int, frame: object) -> None:
    raise KeyboardInterrupt


if __name__ == "__main__":
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _interrupt)
    from trading_ai.main import cli

    cli()
