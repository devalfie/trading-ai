"""
trading_ai.core.exceptions
==========================
Domain-specific exceptions that carry structured context beyond a message.
All exceptions inherit from TradingAIError so callers can catch the root.
"""

from __future__ import annotations

from typing import Any


class TradingAIError(Exception):
    """Root exception for every trading-AI domain error."""
    def __init__(self, message: str, context: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.context: dict[str, Any] = context or {}

    def __str__(self) -> str:
        ctx = ", ".join(f"{k}={v!r}" for k, v in self.context.items())
        return f"{super().__str__()} [{ctx}]" if ctx else super().__str__()


# ── Data ─────────────────────────────────────────────────────

class DataError(TradingAIError):
    """Raised when market data cannot be fetched or parsed."""


class InsufficientDataError(DataError):
    """Raised when a calculation requires more bars than available."""
    def __init__(self, required: int, available: int, indicator: str = "") -> None:
        super().__init__(
            f"Need {required} bars for {indicator!r}, only {available} available.",
            {"required": required, "available": available, "indicator": indicator},
        )


# ── Broker ───────────────────────────────────────────────────

class BrokerError(TradingAIError):
    """Raised for broker connectivity or order-rejection errors."""


class OrderRejectedError(BrokerError):
    """Raised when the broker rejects an order submission."""
    def __init__(self, order_id: str, reason: str) -> None:
        super().__init__(f"Order {order_id!r} rejected: {reason}",
                         {"order_id": order_id, "reason": reason})


class OrderOutcomeUnknownError(BrokerError):
    """
    The broker may or may not hold the order (the reply and the lookup were
    both lost). Not a rejection: nothing may be resubmitted until it is settled.
    """
    def __init__(self, order_id: str, reason: str) -> None:
        super().__init__(f"Order {order_id!r} outcome unknown: {reason}",
                         {"order_id": order_id, "reason": reason})


class BrokerConnectionError(BrokerError):
    """Raised when the broker API is unreachable."""


class AuthenticationError(BrokerError):
    """Raised for invalid API credentials."""


# ── Risk ─────────────────────────────────────────────────────

class RiskError(TradingAIError):
    """Base for all risk-management violations."""


class RiskLimitBreached(RiskError):  # noqa: N818 (public name, kept for compatibility)
    """
    Raised (and caught) when a hard risk limit is breached.
    The trading engine must stop new orders on receipt.
    """
    def __init__(self, limit_type: str, current: float, limit: float) -> None:
        super().__init__(
            f"Risk limit breached — {limit_type}: {current:.4f} > {limit:.4f}",
            {"limit_type": limit_type, "current": current, "limit": limit},
        )
        self.limit_type = limit_type
        self.current    = current
        self.limit      = limit


class InsufficientCapitalError(RiskError):
    """Raised when the portfolio lacks sufficient cash for an order."""
    def __init__(self, required: float, available: float) -> None:
        super().__init__(
            f"Insufficient capital: need {required:.2f}, have {available:.2f}",
            {"required": required, "available": available},
        )


# ── Model ────────────────────────────────────────────────────

class ModelError(TradingAIError):
    """Raised for ML model training or prediction failures."""


class ModelNotTrainedError(ModelError):
    """Raised when predict() is called on an untrained model."""
    def __init__(self, model_name: str) -> None:
        super().__init__(f"Model {model_name!r} has not been trained yet.",
                         {"model_name": model_name})


# ── Configuration ────────────────────────────────────────────

class ConfigurationError(TradingAIError):
    """Raised for invalid or missing configuration values."""


# ── Strategy ─────────────────────────────────────────────────

class StrategyError(TradingAIError):
    """Raised for strategy-level logic errors."""
