"""
Execution quality (phase 3 stream X): marketable limits with a timeout
fallback, TWAP slicing for large orders, and per-fill transaction cost
analysis. Off by default (``TRADING_EXEC_MODE=off``).

Entry points: :class:`SmartExecutionBroker` (wraps the real broker),
:class:`TcaStore` (the ``execution_tca`` table) and
:func:`trading_ai.execution.api.tca_router`.
"""

from trading_ai.execution.broker import SmartExecutionBroker, split_quantity
from trading_ai.execution.config import ExecutionConfig
from trading_ai.execution.quotes import AlpacaQuotes, LastPriceQuotes, Quote, default_quotes
from trading_ai.execution.tca import TcaFill, TcaStore, slippage_bps, summarise

__all__ = [
    "AlpacaQuotes", "ExecutionConfig", "LastPriceQuotes", "Quote", "SmartExecutionBroker",
    "TcaFill", "TcaStore", "default_quotes", "slippage_bps", "split_quantity", "summarise",
]
