"""
trading_ai.mlops
================
Live model operations (phase 3 Track E item 4).

* :mod:`~trading_ai.mlops.drift` — population stability index (PSI) and drift levels.
* :mod:`~trading_ai.mlops.shadow` — challengers run in shadow on live bars (signals
  recorded, never traded), nightly champion-vs-challenger comparison, drift alerts
  and a demotion *recommendation* for the promotion gates. Nothing here changes
  what trades: promotion and demotion stay with the gates and the owner.
"""
