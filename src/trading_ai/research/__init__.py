"""
trading_ai.research
===================
Evidence pipeline for the trading engine (phase 3 Track E).

* :mod:`~trading_ai.research.snapshots` — content-hashed bar snapshots, so every
  result names the exact data it came from and can be reproduced.
* :mod:`~trading_ai.research.tournament` — strategies scored out-of-sample
  through the live engine (``SimRunner``), with deflated Sharpe.
* :mod:`~trading_ai.research.nightly` — the nightly study job for the server:
  snapshot → tournament → JSON report → one-line phone summary.
"""
