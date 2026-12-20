"""Identifier helpers shared by the engine and brokers."""

from __future__ import annotations

import uuid

CLIENT_ID_PREFIX = "tai-"


def new_client_id() -> str:
    """
    A fresh client order id. Sent to the broker as the idempotency key
    (Alpaca's ``client_order_id``, max 128 chars), so a retried or ambiguous
    submit can be looked up instead of placing a duplicate order.
    """
    return f"{CLIENT_ID_PREFIX}{uuid.uuid4().hex}"
