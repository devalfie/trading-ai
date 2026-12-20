"""
trading_ai.core.safety
======================
Guard rails for things that can expose the system or lose real money:

* where the dashboard listens (loopback by default)
* starting a live (real-money) trading session
"""

from __future__ import annotations

import ipaddress
import os
import sys
from collections.abc import Callable

DEFAULT_DASHBOARD_HOST = "127.0.0.1"

# Phrase the operator must type to start live trading interactively.
LIVE_CONFIRM_PHRASE = "LIVE"

# Env var for unattended starts (systemd, docker). Must be exactly this value.
LIVE_CONFIRM_ENV = "TRADING_AI_CONFIRM_LIVE"
LIVE_CONFIRM_ENV_VALUE = "I_UNDERSTAND_REAL_MONEY"


def resolve_dashboard_host(cli_host: str | None = None) -> str:
    """CLI flag wins, then DASHBOARD_HOST, then loopback."""
    host = (cli_host or os.environ.get("DASHBOARD_HOST") or "").strip()
    return host or DEFAULT_DASHBOARD_HOST


def is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_dashboard_bind(host: str, debug: bool) -> list[str]:
    """
    Validate a dashboard bind. Returns warnings to show the operator.

    Raises ValueError for the one combination that is never safe: debug mode
    on a non-loopback address (the Werkzeug debugger allows remote code
    execution).
    """
    if is_loopback(host):
        return []
    if debug:
        raise ValueError(
            f"Refusing to run the dashboard in debug mode on {host}: the debugger "
            "allows remote code execution. Use --host 127.0.0.1 or drop --debug."
        )
    return [
        f"Dashboard is listening on {host}, not just this machine. It is behind a "
        "password login, but anyone who can reach this port can try to log in and "
        "traffic is plain HTTP unless you put HTTPS (e.g. tailscale serve) in front. "
        "Set a strong TRADING_DASHBOARD_PASSWORD and TRADING_DASHBOARD_SECURE_COOKIE=1 "
        "behind HTTPS."
    ]


def confirm_live_trading(
    confirmed_flag: bool = False,
    *,
    prompt: Callable[[str], str] = input,
    is_interactive: bool | None = None,
) -> bool:
    """
    Return True only if the operator has explicitly agreed to trade real money.

    Accepted confirmations, in order:
      1. ``--confirm-live`` flag on the command line
      2. ``TRADING_AI_CONFIRM_LIVE=I_UNDERSTAND_REAL_MONEY`` in the environment
      3. Typing ``LIVE`` at an interactive prompt

    With no terminal and neither 1 nor 2, live trading is refused.
    """
    if confirmed_flag:
        return True
    if os.environ.get(LIVE_CONFIRM_ENV, "").strip() == LIVE_CONFIRM_ENV_VALUE:
        return True

    if is_interactive is None:
        is_interactive = sys.stdin.isatty()
    if not is_interactive:
        return False

    try:
        answer = prompt(
            f"Type {LIVE_CONFIRM_PHRASE} to trade with real money (anything else cancels): "
        )
    except (EOFError, KeyboardInterrupt):
        return False
    return answer.strip() == LIVE_CONFIRM_PHRASE
