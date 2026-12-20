"""
trading_ai.observability
========================
What lets you see the system run: Prometheus metrics (``metrics``), flat
JSON logs with cycle/order/request ids (``logging``), database invariants
(``dbcheck``, used by ``trading-ai db check`` and the DR drill). The Grafana
dashboard, Prometheus config and alert rules live in the repo's top-level
``observability/`` folder; see ``docs/observability.md``.
"""

from trading_ai.observability.logging import (
    configure_logging,
    install_request_ids,
    log_context,
    new_cycle_id,
)
from trading_ai.observability.metrics import (
    REGISTRY,
    Registry,
    TradingMetrics,
    default_metrics,
    install_metrics,
)

__all__ = [
    "REGISTRY",
    "Registry",
    "TradingMetrics",
    "configure_logging",
    "default_metrics",
    "install_metrics",
    "install_request_ids",
    "log_context",
    "new_cycle_id",
]
