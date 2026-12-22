"""
Runs the normal ``trading-ai`` CLI, with one addition for the supervisor: a stop
request (CTRL_BREAK on Windows, SIGTERM elsewhere) becomes KeyboardInterrupt,
the engine's clean-shutdown path (history closed, lease released, positions kept).

The engine only handles that once its trading loop has started, and its API
answers a little before then. A request that arrives earlier is therefore held
and delivered as soon as the loop starts; raised at once, it would end start-up
half way, with "Aborted!" and exit code 1.
"""

from __future__ import annotations

import signal
from typing import Any


class StopRequest:
    def __init__(self) -> None:
        self.pending = False
        self.running = False

    def __call__(self, signum: int = 0, frame: object = None) -> None:
        if self.running:
            raise KeyboardInterrupt
        self.pending = True

    def guard(self, service_class: Any) -> None:
        """Make ``service_class.run_forever`` deliver a held request."""
        original = service_class.run_forever

        def run_forever(service: Any) -> None:
            self.running = True
            if self.pending:
                raise KeyboardInterrupt
            original(service)

        service_class.run_forever = run_forever


if __name__ == "__main__":
    stop = StopRequest()
    for name in ("SIGBREAK", "SIGTERM"):    # before the slow imports below
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), stop)
    from trading_ai.main import cli
    from trading_ai.runtime.service import TradingService

    stop.guard(TradingService)
    cli()
