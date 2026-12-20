"""
trading_ai.api
==============
Private, token-protected HTTP API for the phone app.

Read-only views of the account, positions, trades and P&L, plus
pause / resume of order placement. There are deliberately NO endpoints
that move money (deposit / withdraw) or place orders.

Designed to be reached only over a private network (Tailscale): the
server binds to loopback or a Tailscale address and rejects clients
from any other network.
"""

from trading_ai.api.app import create_app
from trading_ai.api.config import ApiSettings

__all__ = ["ApiSettings", "create_app"]
