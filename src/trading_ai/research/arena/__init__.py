"""
trading_ai.research.arena
=========================
The backtest arena (phase 4, A1): one command scores any engine candidate the
same way, through the live engine (``SimRunner``), and counts every attempt.

* :mod:`.data`        real daily prices from pinned sources (no API keys)
* :mod:`.candidates`  what is being scored: a strategies config + ``TRADING_*`` env
* :mod:`.suites`      fixed test sets (symbols + dates)
* :mod:`.engine`      builds the engine as ``trading-ai run`` does and replays a window
* :mod:`.scoring`     Sharpe + bootstrap CI, deflated Sharpe, CAGR, drawdown, exposure...
* :mod:`.ledger`      append-only trial ledger; its size feeds the deflated Sharpe
* :mod:`.leaderboard` the generated leaderboard (never hand-edited)

CLI: ``scripts/arena.py``. The scoreboard for merges is ``scripts/benchmark.py``.
"""

from __future__ import annotations
