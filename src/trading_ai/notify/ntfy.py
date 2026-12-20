"""
trading_ai.notify.ntfy
======================
Push alerts through ntfy (https://ntfy.sh, or a self-hosted server). The ntfy
Android app subscribes to the topic and shows the alerts as notifications.

Environment::

    TRADING_NOTIFY_NTFY_URL    server root, default https://ntfy.sh
    TRADING_NOTIFY_NTFY_TOPIC  topic name (required to enable alerts)
    TRADING_NOTIFY_NTFY_TOKEN  access token for protected topics (optional)

Anyone who knows a topic on a public server can read it, so on ntfy.sh
without a token the topic must be long and random (>= 20 characters, e.g.
``trading-ai mobile-token`` output). Self-hosting with a token is better.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

import httpx
from loguru import logger

from trading_ai.notify.base import Alert, AlertThrottle

DEFAULT_URL = "https://ntfy.sh"
MIN_PUBLIC_TOPIC_LENGTH = 20
PUBLIC_HOSTS = frozenset({"ntfy.sh"})


class NotifyConfigError(ValueError):
    """Raised when alerts are configured in an unsafe or broken way."""


class NtfyNotifier:
    """
    Sends each alert as one JSON POST to the ntfy root URL. ``send`` never
    raises: network errors are logged and reported as False, so a flaky
    notification server can never break trading. Rate-limited by
    :class:`AlertThrottle`.
    """

    def __init__(self, topic: str, url: str = DEFAULT_URL, token: str | None = None,
                 timeout: float = 5.0, throttle: AlertThrottle | None = None,
                 client: httpx.Client | None = None,
                 click_url: str | None = None) -> None:
        topic = topic.strip()
        if not topic or "/" in topic:
            raise NotifyConfigError("ntfy topic must be a non-empty name without '/'")
        parsed = urlparse(url)
        if parsed.scheme not in ("https", "http") or not parsed.hostname:
            raise NotifyConfigError(f"ntfy URL must be http(s)://host, got {url!r}")
        if parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1"):
            raise NotifyConfigError("ntfy URL must use https unless it is localhost")
        if (parsed.hostname in PUBLIC_HOSTS and not token
                and len(topic) < MIN_PUBLIC_TOPIC_LENGTH):
            raise NotifyConfigError(
                f"Topics on public {parsed.hostname} can be read by anyone who guesses "
                f"them: use a random topic of at least {MIN_PUBLIC_TOPIC_LENGTH} "
                "characters, or a token on a protected topic.")
        self.topic = topic
        self.url = url.rstrip("/") + "/"
        self.timeout = timeout
        self.throttle = throttle or AlertThrottle()
        self.click_url = click_url
        self._headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._client = client
        self.sent = 0
        self.failed = 0

    @classmethod
    def from_env(cls, env: Callable[[str], str | None] = os.environ.get) -> NtfyNotifier | None:
        """Build from ``TRADING_NOTIFY_NTFY_*``; None when no topic is set."""
        topic = (env("TRADING_NOTIFY_NTFY_TOPIC") or "").strip()
        if not topic:
            return None
        return cls(topic=topic,
                   url=(env("TRADING_NOTIFY_NTFY_URL") or DEFAULT_URL).strip(),
                   token=(env("TRADING_NOTIFY_NTFY_TOKEN") or "").strip() or None)

    def payload(self, alert: Alert) -> dict[str, Any]:
        body: dict[str, Any] = {
            "topic": self.topic,
            "title": alert.title[:120],
            "message": alert.message[:1000],
            "priority": alert.priority_value,
        }
        if alert.tags:
            body["tags"] = list(alert.tags)
        if self.click_url:
            body["click"] = self.click_url
        return body

    def send(self, alert: Alert) -> bool:
        if not self.throttle.allow(alert):
            return False
        try:
            if self._client is not None:
                resp = self._client.post(self.url, json=self.payload(alert),
                                         headers=self._headers, timeout=self.timeout)
            else:
                resp = httpx.post(self.url, json=self.payload(alert),
                                  headers=self._headers, timeout=self.timeout)
            if resp.status_code >= 400:
                self.failed += 1
                logger.warning(f"ntfy rejected alert ({resp.status_code}): {alert.title}")
                return False
        except Exception as exc:  # noqa: BLE001 — alerts must never break the engine
            self.failed += 1
            logger.warning(f"ntfy alert failed: {type(exc).__name__}: {exc}")
            return False
        self.sent += 1
        return True
