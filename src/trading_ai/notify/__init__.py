"""
trading_ai.notify
=================
Phone alerts for the trading engine (fills, blocked orders, breaker trips,
exits, pauses, kills, funding, reconciliation). See docs/security.md.
"""

from trading_ai.notify.background import BackgroundNotifier
from trading_ai.notify.base import Alert, AlertThrottle, MemoryNotifier, Notifier, NullNotifier
from trading_ai.notify.ntfy import NotifyConfigError, NtfyNotifier
from trading_ai.notify.subscriber import (
    DEFAULT_KINDS,
    NotifyingSubscriber,
    attach_funding_notifier,
    attach_notifier,
    notifier_from_env,
)

__all__ = [
    "DEFAULT_KINDS",
    "Alert",
    "AlertThrottle",
    "BackgroundNotifier",
    "MemoryNotifier",
    "Notifier",
    "NotifyConfigError",
    "NotifyingSubscriber",
    "NtfyNotifier",
    "NullNotifier",
    "attach_funding_notifier",
    "attach_notifier",
    "notifier_from_env",
]
