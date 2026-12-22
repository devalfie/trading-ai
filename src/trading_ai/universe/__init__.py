"""Whole-market daily scan: list every US stock and ETF, keep their daily bars,
and shortlist the liquid ones. Needs no API keys (Alpaca paper keys are optional). Entry point:
``scripts/market_scan.py``. Nothing here places orders.

:mod:`listing` reads the Nasdaq Trader symbol directory, :mod:`bars` keeps one
Parquet file per symbol up to date, :mod:`scan` filters, ranks and writes the
dated shortlist. A scan that is stale or incomplete shortlists nothing.
"""

from trading_ai.universe.scan import load_shortlist

__all__ = ["load_shortlist"]
