"""
trading_ai.api.server
=====================
Run the API with uvicorn in a background thread next to the engine loop.
"""

from __future__ import annotations

import threading
from typing import Any

from trading_ai.api.app import create_app
from trading_ai.api.config import ApiSettings
from trading_ai.api.history import HistorySource
from trading_ai.api.security import install_security
from trading_ai.api.trades import TradeSource
from trading_ai.data.fx import pound_rate_from_env
from trading_ai.engine.decision_engine import DecisionEngine
from trading_ai.funding.service import FundingService
from trading_ai.storage.audit import AuditLog


def start_api_thread(
    engine: DecisionEngine,
    settings: ApiSettings,
    trade_source: TradeSource | None = None,
    history: HistorySource | None = None,
    funding: FundingService | None = None,
    audit: AuditLog | None = None,
    devices: Any | None = None,
    notifier: Any | None = None,
    explanations: Any | None = None,
    reports: Any | None = None,
    push: Any | None = None,
    controls: Any | None = None,
    accounts: Any | None = None,
    governance: Any | None = None,
    tca: Any | None = None,
) -> threading.Thread:
    import uvicorn

    app = create_app(engine, settings, trade_source, history, funding, audit,
                     devices=devices, notifier=notifier, explanations=explanations,
                     reports=reports, push=push, controls=controls,
                     accounts=accounts, governance=governance, tca=tca,
                     pounds=pound_rate_from_env())
    # GET /metrics (loopback, or Bearer TRADING_METRICS_TOKEN), engine counters,
    # and an X-Request-ID on every response for log correlation.
    from trading_ai.observability import install_metrics, install_request_ids
    install_metrics(app, engine)
    install_request_ids(app)
    # Brute-force lockout, write rate limits and body size cap (TRADING_API_* env).
    install_security(app, settings)
    config = uvicorn.Config(
        app,
        host=settings.host,
        port=settings.port,
        log_level="warning",
        access_log=False,      # don't write tokens/paths to stdout
        server_header=False,
        proxy_headers=False,   # never trust X-Forwarded-For for the allow-list
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="trading-api", daemon=True)
    thread.start()
    return thread
