"""
trading_ai.notify.webpush
=========================
Real-time phone alerts without Firebase (phase 2 W2).

The app registers with a UnifiedPush distributor (the ntfy Android app, pointed at
ntfy.sh or a self-hosted ntfy) and gets a push *endpoint* URL plus WebPush keys.
It sends them here with ``PUT /api/v1/devices/me/push``. For every alert,
:class:`WebPushNotifier` encrypts the message to each phone's keys (RFC 8291,
``aes128gcm``) and POSTs it to that endpoint, so the push server only ever sees
ciphertext. Endpoints that answer 404/410 are gone and are deleted.

Environment (all optional)::

    TRADING_PUSH_VAPID_PRIVATE_KEY   VAPID key (PEM, or raw base64url) to sign pushes;
                                     ntfy doesn't need one. `trading-ai` can print one
                                     with :func:`generate_vapid_private_key`.
    TRADING_PUSH_VAPID_SUBJECT       contact for the push service, default mailto:admin@localhost
    TRADING_PUSH_DISABLED=1          turn web push off

Wiring (conductor)::

    store = PushStore(engine); store.create_tables()
    webpush = WebPushNotifier.from_env(store, is_active=lambda d: (x := devices.get(d)) is not None and x.active)
    notifier = combine(notifier, BackgroundNotifier(webpush, name="webpush"))
    app.include_router(push_router(store, authz, sender=webpush))
"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Request, Response, status
from loguru import logger
from pydantic import BaseModel, Field
from sqlalchemy import Column, DateTime, MetaData, String, Table, delete, select
from sqlalchemy.engine import Engine

from trading_ai.notify.base import Alert, AlertThrottle, Notifier

Level = Literal["info", "warning", "critical"]
LEVELS: dict[str, int] = {"info": 0, "warning": 1, "critical": 2}
MAX_ENDPOINT_LENGTH = 2048
PUSH_TTL_SECONDS = 6 * 3600          # a push older than this is not worth delivering
GONE = frozenset({404, 410})


def level_of(alert: Alert) -> Level:
    """Map an alert's ntfy-style priority to the app's three levels."""
    if alert.priority == "urgent":
        return "critical"
    if alert.priority == "high":
        return "warning"
    return "info"


# ── storage ───────────────────────────────────────────────────

metadata = MetaData()

push_subscriptions = Table(
    "push_subscriptions", metadata,
    Column("device_id", String(32), primary_key=True),   # one endpoint per paired phone
    Column("endpoint", String(MAX_ENDPOINT_LENGTH), nullable=False),
    Column("p256dh", String(128), nullable=False),        # phone's public key, base64url
    Column("auth", String(64), nullable=False),           # phone's auth secret, base64url
    Column("min_level", String(16), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)


@dataclass(frozen=True)
class Subscription:
    device_id: str
    endpoint: str
    p256dh: str
    auth: str
    min_level: str = "info"

    def wants(self, level: str) -> bool:
        return LEVELS.get(level, 0) >= LEVELS.get(self.min_level, 0)

    def info(self) -> dict[str, Any]:
        return {"endpoint": self.endpoint, "keys": {"p256dh": self.p256dh, "auth": self.auth}}


class PushStore:
    """Push endpoints, keyed by device. Own MetaData: no schema version needed."""

    def __init__(self, engine: Engine, clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self.engine = engine
        self._clock = clock

    def create_tables(self) -> None:
        metadata.create_all(self.engine)

    def upsert(self, sub: Subscription) -> None:
        now = self._clock()
        with self.engine.begin() as conn:
            conn.execute(delete(push_subscriptions).where(push_subscriptions.c.device_id == sub.device_id))
            conn.execute(push_subscriptions.insert().values(
                device_id=sub.device_id, endpoint=sub.endpoint, p256dh=sub.p256dh, auth=sub.auth,
                min_level=sub.min_level, created_at=now, updated_at=now))

    def remove(self, device_id: str) -> bool:
        with self.engine.begin() as conn:
            return conn.execute(delete(push_subscriptions).where(
                push_subscriptions.c.device_id == device_id)).rowcount > 0

    def remove_endpoint(self, endpoint: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(delete(push_subscriptions).where(push_subscriptions.c.endpoint == endpoint))

    def get(self, device_id: str) -> Subscription | None:
        return next((s for s in self.list() if s.device_id == device_id), None)

    def list(self) -> list[Subscription]:
        with self.engine.connect() as conn:
            rows = conn.execute(select(push_subscriptions)).mappings().all()
        return [Subscription(r["device_id"], r["endpoint"], r["p256dh"], r["auth"], r["min_level"]) for r in rows]


# ── validation ────────────────────────────────────────────────

class PushConfigError(ValueError):
    """A subscription the server refuses to store."""


def _b64url(value: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (ValueError, TypeError) as exc:
        raise PushConfigError("keys must be base64url") from exc


def validate_endpoint(url: str) -> str:
    """
    https only, no credentials, and never a loopback/private/link-local IP literal, so a
    phone token can't make the server POST into its own network (SSRF). Host names such
    as a self-hosted ntfy on Tailscale (*.ts.net) are fine.
    """
    url = url.strip()
    if len(url) > MAX_ENDPOINT_LENGTH:
        raise PushConfigError("endpoint is too long")
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise PushConfigError("endpoint must be an https:// URL")
    if parsed.username or parsed.password:
        raise PushConfigError("endpoint must not contain credentials")
    host = parsed.hostname.lower()
    if host == "localhost" or host.endswith(".localhost"):
        raise PushConfigError("endpoint must not point at this machine")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return url
    if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
        raise PushConfigError("endpoint must not be a private address")
    return url


def validate_keys(p256dh: str, auth: str) -> None:
    """p256dh: uncompressed P-256 point (65 bytes, 0x04...). auth: 16-byte secret (RFC 8291)."""
    key = _b64url(p256dh)
    if len(key) != 65 or key[0] != 0x04:
        raise PushConfigError("p256dh must be an uncompressed P-256 public key")
    if len(_b64url(auth)) != 16:
        raise PushConfigError("auth must be 16 bytes")


# ── sending ───────────────────────────────────────────────────

Sender = Callable[[dict[str, Any], str], int]
"""(subscription_info, json payload) → HTTP status from the push server."""


def pywebpush_sender(vapid_private_key: str | None, vapid_subject: str, timeout: float = 5.0) -> Sender:
    """Encrypts with pywebpush (RFC 8291 aes128gcm) and returns the push server's status."""
    from pywebpush import WebPushException, webpush

    claims = {"sub": vapid_subject} if vapid_private_key else None

    def send(info: dict[str, Any], payload: str) -> int:
        try:
            resp = webpush(info, payload, vapid_private_key=vapid_private_key, vapid_claims=claims,
                           ttl=PUSH_TTL_SECONDS, timeout=timeout,
                           headers={"Urgency": "high"} if '"critical"' in payload else None)
        except WebPushException as exc:
            return exc.response.status_code if exc.response is not None else 0
        return int(getattr(resp, "status_code", 201))

    return send


def payload_for(alert: Alert, level: str) -> str:
    """What the phone decrypts. Small (push servers cap at ~4 KB) and JSON."""
    body: dict[str, object] = {"title": alert.title[:120], "message": alert.message[:1000], "level": level, "kind": alert.kind}
    for key in ("activity_id", "transfer_id"):
        if key in alert.data:
            body[key] = alert.data[key]
    return json.dumps(body, separators=(",", ":"), default=str)


class WebPushNotifier:
    """
    Fans one alert out to every registered phone that wants its level. ``send`` never
    raises. Revoked devices and dead endpoints (404/410) are removed.
    """

    def __init__(self, store: PushStore, sender: Sender, *,
                 is_active: Callable[[str], bool] | None = None,
                 throttle: AlertThrottle | None = None,
                 vapid_public_key: str | None = None) -> None:
        self.store = store
        self.sender = sender
        self.is_active = is_active
        self.throttle = throttle or AlertThrottle()
        self.vapid_public_key = vapid_public_key
        self.sent = 0
        self.failed = 0

    @classmethod
    def from_env(cls, store: PushStore, *, is_active: Callable[[str], bool] | None = None,
                 env: Callable[[str], str | None] = os.environ.get) -> WebPushNotifier | None:
        if (env("TRADING_PUSH_DISABLED") or "").strip() in ("1", "true", "yes"):
            return None
        key = (env("TRADING_PUSH_VAPID_PRIVATE_KEY") or "").strip() or None
        subject = (env("TRADING_PUSH_VAPID_SUBJECT") or "mailto:admin@localhost").strip()
        public = vapid_public_key(key) if key else None
        return cls(store, pywebpush_sender(key, subject), is_active=is_active, vapid_public_key=public)

    def send(self, alert: Alert) -> bool:
        if not self.throttle.allow(alert):
            return False
        return self.deliver(alert, self._targets(level_of(alert)))

    def send_test(self, device_id: str) -> bool:
        """The app's "send a test alert" button: one push to one device, unthrottled."""
        sub = self.store.get(device_id)
        if sub is None:
            return False
        test = Alert("Test alert", "Push alerts reach this phone.", priority="default", kind="test")
        return self.deliver(test, [sub], level="info")

    def _targets(self, level: str) -> list[Subscription]:
        try:
            subs = self.store.list()
        except Exception as exc:                      # never break the engine
            logger.error(f"webpush: can't read subscriptions: {exc}")
            return []
        out = []
        for s in subs:
            if self.is_active is not None and not self.is_active(s.device_id):
                self._forget(s, "device revoked")
                continue
            if s.wants(level):
                out.append(s)
        return out

    def deliver(self, alert: Alert, subs: Iterable[Subscription], level: str | None = None) -> bool:
        payload = payload_for(alert, level or level_of(alert))
        ok = False
        for s in subs:
            try:
                code = self.sender(s.info(), payload)
            except Exception as exc:
                logger.warning(f"webpush: send to {s.device_id} failed: {exc}")
                code = 0
            if 200 <= code < 300:
                ok = True
                self.sent += 1
            else:
                self.failed += 1
                if code in GONE:
                    self._forget(s, f"endpoint gone ({code})")
                else:
                    logger.warning(f"webpush: push server answered {code} for {s.device_id}")
        return ok

    def _forget(self, s: Subscription, why: str) -> None:
        logger.info(f"webpush: removing push endpoint of {s.device_id}: {why}")
        try:
            self.store.remove(s.device_id)
        except Exception as exc:
            logger.error(f"webpush: couldn't remove endpoint: {exc}")


class CombinedNotifier:
    """Sends each alert through several notifiers (e.g. ntfy topic + web push)."""

    def __init__(self, *notifiers: Notifier) -> None:
        self.notifiers = [n for n in notifiers if n is not None]

    def send(self, alert: Alert) -> bool:
        results = []
        for n in self.notifiers:
            try:
                results.append(bool(n.send(alert)))
            except Exception as exc:  # pragma: no cover - notifiers promise not to raise
                logger.error(f"notifier {type(n).__name__} raised: {exc}")
                results.append(False)
        return any(results)


def combine(*notifiers: Notifier | None) -> Notifier | None:
    """None-tolerant: returns the single notifier, a CombinedNotifier, or None."""
    present = [n for n in notifiers if n is not None]
    if not present:
        return None
    return present[0] if len(present) == 1 else CombinedNotifier(*present)


# ── VAPID helpers ─────────────────────────────────────────────

def generate_vapid_private_key() -> str:
    """A new VAPID key as PEM, for TRADING_PUSH_VAPID_PRIVATE_KEY."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()


def vapid_public_key(private_key: str) -> str | None:
    """Public half (base64url, uncompressed point) the app passes to its distributor."""
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        if "BEGIN" in private_key:
            key = serialization.load_pem_private_key(private_key.encode(), password=None)
        else:
            raw = base64.urlsafe_b64decode(private_key + "=" * (-len(private_key) % 4))
            if len(raw) != 32:
                raise ValueError("a raw VAPID key is 32 bytes (base64url)")
            key = ec.derive_private_key(int.from_bytes(raw, "big"), ec.SECP256R1())
        if not isinstance(key, ec.EllipticCurvePrivateKey):
            return None
        raw = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    except Exception as exc:
        logger.error(f"webpush: invalid VAPID key: {exc}")
        return None


# ── HTTP ──────────────────────────────────────────────────────

class PushIn(BaseModel):
    endpoint: str = Field(max_length=MAX_ENDPOINT_LENGTH)
    p256dh: str = Field(max_length=128)
    auth: str = Field(max_length=64)
    min_level: Level = "info"


class PushOut(BaseModel):
    device_id: str
    min_level: str
    vapid_public_key: str | None


def push_router(store: PushStore, authz: Any, *, sender: WebPushNotifier | None = None) -> APIRouter:
    """
    PUT    /api/v1/devices/me/push        register/replace this phone's endpoint   [read]
    DELETE /api/v1/devices/me/push        stop pushes to this phone                [read]
    POST   /api/v1/devices/me/push/test   send this phone one test push            [read]

    Only paired devices (W1) can register: a shared legacy token has no device to push to.
    ``authz`` is the :class:`trading_ai.api.devices.Authorizer`.
    """
    router = APIRouter(prefix="/api/v1/devices/me/push")
    read = authz.require_scope("read")

    def _device_id(request: Request) -> str:
        who = read(request)
        if who.device_id is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                "pair this phone (trading-ai pair) to get push alerts")
        return str(who.device_id)

    @router.put("", response_model=PushOut)
    def register(body: PushIn, request: Request) -> PushOut:
        device_id = _device_id(request)
        try:
            endpoint = validate_endpoint(body.endpoint)
            validate_keys(body.p256dh, body.auth)
        except PushConfigError as exc:
            raise HTTPException(422, str(exc)) from exc
        store.upsert(Subscription(device_id, endpoint, body.p256dh, body.auth, body.min_level))
        logger.info(f"webpush: device {device_id} registered for {body.min_level}+ alerts")
        return PushOut(device_id=device_id, min_level=body.min_level,
                       vapid_public_key=sender.vapid_public_key if sender else None)

    @router.delete("", status_code=status.HTTP_204_NO_CONTENT)
    def unregister(request: Request) -> Response:
        store.remove(_device_id(request))
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.post("/test", status_code=status.HTTP_202_ACCEPTED)
    def test(request: Request) -> dict[str, bool]:
        device_id = _device_id(request)
        if store.get(device_id) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "this phone has no push endpoint")
        if sender is None:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "web push is turned off on this server")
        return {"delivered": sender.send_test(device_id)}

    return router
