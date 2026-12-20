"""
trading_ai.api.devices
======================
Per-device phone credentials, issued by scanning a QR code.

How pairing works
-----------------
1. On the server, ``trading-ai pair --name "Pixel" --scopes read,control``
   stores the SHA-256 of a fresh one-time code (5 minutes, single use) and
   prints a QR code holding::

       tradingai://pair?u=<https url of the API>&c=<code>&p=<SPKI pins>

2. The phone scans it and calls ``POST /api/v1/pair`` with the code. That
   route needs no token (the code *is* the credential), sits behind the same
   private-network filter and lockout as every other route, and has its own
   strict failure limit on top.
3. The server answers with a long random device token, once. Only the token's
   SHA-256 is stored, so a copy of the database can't be used to sign in.
4. Every request looks the token up again, so ``trading-ai devices revoke``
   (or the phone's own "remove this device") takes effect on the very next
   request, without a restart.

Scopes: ``read`` (always), ``control`` (pause/resume/kill) and ``funding``
(deposit/withdraw). A device only gets the scopes printed into its code.

The legacy ``TRADING_API_TOKEN`` / ``_CONTROL_TOKEN`` / ``_FUNDING_TOKEN``
variables keep working (as read, read+control and read+funding), with a
deprecation warning at start-up.

Wiring (see :func:`devices_router` and :class:`Authorizer`)::

    registry = DeviceRegistry(store.engine)
    authz = Authorizer.from_settings(settings, registry)
    app.include_router(devices_router(registry, authz, notifier=..., audit=...))
    control = [Depends(authz.require_scope("control"))]
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, HTTPException, Request, status
from loguru import logger
from pydantic import BaseModel, Field
from sqlalchemy import and_, insert, select, update
from sqlalchemy.engine import Engine

from trading_ai.api.security import caller_key
from trading_ai.storage.devices_schema import create_tables, devices, pairing_codes

if TYPE_CHECKING:
    from trading_ai.api.config import ApiSettings
    from trading_ai.notify.base import Notifier
    from trading_ai.storage.audit import AuditLog

Scope = Literal["read", "control", "funding"]
SCOPES: tuple[str, ...] = ("read", "control", "funding")

CODE_TTL = timedelta(minutes=5)
TOKEN_PREFIX = "tai_"          # makes a leaked device token easy to spot (and grep for)
# Crockford base32: no I, L, O or U, so a code typed by hand can't be misread.
CODE_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
CODE_LENGTH = 10               # 50 bits; with 5-minute single-use codes and the limiter, plenty
LAST_SEEN_EVERY = timedelta(seconds=60)   # don't write on every request

PUBLIC_URL_ENV_VAR = "TRADING_API_PUBLIC_URL"
PIN_SET_ENV_VAR = "TRADING_API_PIN_SET"

# SHA-256 of the SubjectPublicKeyInfo of Let's Encrypt's two roots, base64.
# `tailscale serve` certificates are Let's Encrypt and renew every ~60 days,
# so pinning the leaf would break the app on each renewal; the roots last
# until 2035 (X1, RSA) and 2040 (X2, ECDSA). Two pins = one is the backup.
# Checked 2026-12-20 against the ISRG Root X1/X2 certificates:
#   openssl x509 -pubkey -noout | openssl pkey -pubin -outform der
#     | openssl dgst -sha256 -binary | base64
ISRG_ROOT_X1_PIN = "C5+lpZ7tcVwmwQIMcRtPbsQtWLABXhQzejna0wHFr8M="
ISRG_ROOT_X2_PIN = "diGVwiVYbubAI3RW4hB9xU8e/CH2GnkuvVFZE8zmgzI="
DEFAULT_PINS: tuple[str, ...] = (ISRG_ROOT_X1_PIN, ISRG_ROOT_X2_PIN)


class DeviceError(Exception):
    """A pairing or device action that can't be done. ``message`` is safe to show."""

    def __init__(self, message: str, http_status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.http_status = http_status


# ── value objects ─────────────────────────────────────────────

@dataclass(frozen=True)
class Device:
    device_id: str
    name: str
    scopes: frozenset[str]
    created_at: datetime
    last_seen_at: datetime | None = None
    last_ip: str | None = None
    revoked_at: datetime | None = None

    @property
    def active(self) -> bool:
        return self.revoked_at is None


@dataclass(frozen=True)
class PairingCode:
    code: str                  # plaintext, shown once; formatted XXXXX-XXXXX
    name: str
    scopes: frozenset[str]
    expires_at: datetime


@dataclass(frozen=True)
class Principal:
    """Who made a request: a paired device, or one of the legacy env tokens."""
    kind: Literal["device", "legacy"]
    label: str                 # device name, or "legacy-read" / "legacy-control" / ...
    scopes: frozenset[str]
    device_id: str | None = None

    def has(self, scope: str) -> bool:
        return scope in self.scopes


# ── helpers ───────────────────────────────────────────────────

def _now() -> datetime:
    return datetime.now(UTC)


def _aware(ts: datetime | None) -> datetime | None:
    """SQLite hands back naive datetimes; everything here is stored as UTC."""
    if ts is None:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def parse_scopes(raw: str | Iterable[str]) -> frozenset[str]:
    """``"read,control"`` → {"read", "control"}. ``read`` is always included."""
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    scopes = {s.strip().lower() for s in items if s and s.strip()}
    unknown = scopes - set(SCOPES)
    if unknown:
        raise DeviceError(f"unknown scope(s): {', '.join(sorted(unknown))}; "
                          f"use {', '.join(SCOPES)}")
    return frozenset(scopes | {"read"})


def format_scopes(scopes: Iterable[str]) -> str:
    """Stable, canonical order (read,control,funding)."""
    s = set(scopes)
    return ",".join(x for x in SCOPES if x in s)


def generate_code() -> str:
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
    return f"{raw[:5]}-{raw[5:]}"


def normalize_code(code: str) -> str:
    """Forgiving for hand entry: case, spaces, dashes, and O/I/L look-alikes."""
    cleaned = "".join(ch for ch in code.upper() if ch.isalnum())
    return cleaned.translate(str.maketrans({"O": "0", "I": "1", "L": "1"}))


def generate_device_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def validate_public_url(url: str) -> str:
    """The QR's ``u``: must be https (the app refuses anything else)."""
    url = url.strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise DeviceError(
            f"The API address in the QR must be an https:// URL (got {url!r}). "
            "Use your `tailscale serve` address, e.g. https://box.tail1234.ts.net")
    if parts.query or parts.fragment or parts.username or parts.password:
        raise DeviceError("The API address must not contain a query, fragment or login.")
    return url


def pairing_uri(public_url: str, code: str, pins: Iterable[str] = DEFAULT_PINS) -> str:
    """The text inside the QR code."""
    query = urlencode({"u": validate_public_url(public_url),
                       "c": code,
                       "p": ",".join(pins)})
    return f"tradingai://pair?{query}"


def pins_from_env(env: Callable[[str], str | None] = os.environ.get) -> tuple[str, ...]:
    """``TRADING_API_PIN_SET`` (comma list of base64 SPKI SHA-256) or the ISRG roots."""
    raw = (env(PIN_SET_ENV_VAR) or "").strip()
    if not raw:
        return DEFAULT_PINS
    pins = tuple(p.strip() for p in raw.split(",") if p.strip())
    for p in pins:
        try:
            if len(base64.b64decode(p, validate=True)) != 32:
                raise ValueError
        except ValueError as exc:
            raise DeviceError(f"{PIN_SET_ENV_VAR}: {p!r} is not a base64 SHA-256 pin") from exc
    if len(pins) < 2:
        raise DeviceError(f"{PIN_SET_ENV_VAR} needs at least two pins (one is the backup).")
    return pins


# ── registry ──────────────────────────────────────────────────

class DeviceRegistry:
    """
    Paired devices and pending pairing codes, in the trading database.
    Thread-safe (each call is its own transaction); used by both the API
    process and the ``trading-ai pair`` / ``devices`` CLI.
    """

    def __init__(self, engine: Engine, clock: Callable[[], datetime] = _now) -> None:
        self.engine = engine
        self._clock = clock
        create_tables(engine)

    # pairing ------------------------------------------------------

    def create_pairing_code(self, name: str, scopes: str | Iterable[str],
                            ttl: timedelta = CODE_TTL) -> PairingCode:
        name = name.strip()
        if not name or len(name) > 64:
            raise DeviceError("device name must be 1-64 characters")
        if ttl <= timedelta(0) or ttl > CODE_TTL:
            raise DeviceError("pairing codes last at most 5 minutes")
        parsed = parse_scopes(scopes)
        code = generate_code()
        now = self._clock()
        with self.engine.begin() as conn:
            conn.execute(insert(pairing_codes).values(
                code_sha256=_sha256(normalize_code(code)), name=name,
                scopes=format_scopes(parsed), created_at=now, expires_at=now + ttl))
        return PairingCode(code=code, name=name, scopes=parsed, expires_at=now + ttl)

    def redeem(self, code: str, client: str | None = None) -> tuple[Device, str]:
        """
        Swap a one-time code for a new device and its token (returned once).
        Raises DeviceError(401) for an unknown, used or expired code. The
        claim is a single conditional UPDATE, so two phones racing with the
        same code can't both win.
        """
        digest = _sha256(normalize_code(code))
        now = self._clock()
        device_id = "dev_" + secrets.token_hex(8)
        token = generate_device_token()
        with self.engine.begin() as conn:
            claimed = conn.execute(
                update(pairing_codes)
                .where(and_(pairing_codes.c.code_sha256 == digest,
                            pairing_codes.c.used_at.is_(None),
                            pairing_codes.c.expires_at > now))
                .values(used_at=now, device_id=device_id)
            ).rowcount
            if claimed != 1:
                raise DeviceError("invalid or expired pairing code", status.HTTP_401_UNAUTHORIZED)
            row = conn.execute(select(pairing_codes.c.name, pairing_codes.c.scopes)
                               .where(pairing_codes.c.code_sha256 == digest)).one()
            conn.execute(insert(devices).values(
                device_id=device_id, name=row.name, scopes=row.scopes,
                token_sha256=_sha256(token), created_at=now,
                last_seen_at=now, last_ip=client))
        device = Device(device_id=device_id, name=row.name,
                        scopes=parse_scopes(row.scopes), created_at=now,
                        last_seen_at=now, last_ip=client)
        return device, token

    def purge_expired_codes(self) -> int:
        """Delete codes that expired or were used more than a day ago."""
        cutoff = self._clock() - timedelta(days=1)
        with self.engine.begin() as conn:
            return conn.execute(
                pairing_codes.delete().where(pairing_codes.c.expires_at < cutoff)).rowcount

    # devices --------------------------------------------------------

    def authenticate(self, token: str, client: str | None = None) -> Device | None:
        """The active device holding ``token``, or None. Never logs the token."""
        if not token.startswith(TOKEN_PREFIX):
            return None
        digest = _sha256(token)
        with self.engine.connect() as conn:
            row = conn.execute(select(devices).where(devices.c.token_sha256 == digest)).first()
        # The lookup is by hash, so its timing reveals nothing about the token;
        # compare_digest is belt and braces against a collation surprise.
        if row is None or not secrets.compare_digest(row.token_sha256, digest):
            return None
        device = self._device(row)
        if not device.active:
            return None
        self._touch(device, client)
        return device

    def _touch(self, device: Device, client: str | None) -> None:
        now = self._clock()
        last = device.last_seen_at
        if last is not None and now - last < LAST_SEEN_EVERY and client == device.last_ip:
            return
        try:
            with self.engine.begin() as conn:
                conn.execute(update(devices).where(devices.c.device_id == device.device_id)
                             .values(last_seen_at=now, last_ip=client))
        except Exception as exc:  # noqa: BLE001 - bookkeeping must never block a request
            logger.warning(f"devices: couldn't update last_seen for {device.device_id}: {exc}")

    def get(self, device_id: str) -> Device | None:
        with self.engine.connect() as conn:
            row = conn.execute(select(devices).where(devices.c.device_id == device_id)).first()
        return self._device(row) if row is not None else None

    def list(self, include_revoked: bool = False) -> list[Device]:
        q = select(devices).order_by(devices.c.created_at)
        if not include_revoked:
            q = q.where(devices.c.revoked_at.is_(None))
        with self.engine.connect() as conn:
            return [self._device(r) for r in conn.execute(q)]

    def revoke(self, device_id: str) -> bool:
        """Revoke a device. False if it doesn't exist or was already revoked."""
        with self.engine.begin() as conn:
            return conn.execute(
                update(devices)
                .where(and_(devices.c.device_id == device_id, devices.c.revoked_at.is_(None)))
                .values(revoked_at=self._clock())
            ).rowcount == 1

    def has_active_scope(self, scope: str) -> bool:
        return any(scope in d.scopes for d in self.list())

    @staticmethod
    def _device(row: Any) -> Device:
        return Device(
            device_id=row.device_id, name=row.name, scopes=parse_scopes(row.scopes),
            created_at=_aware(row.created_at),  # type: ignore[arg-type]
            last_seen_at=_aware(row.last_seen_at), last_ip=row.last_ip,
            revoked_at=_aware(row.revoked_at),
        )


# ── authorization ─────────────────────────────────────────────

def _bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing bearer token",
                            headers={"WWW-Authenticate": "Bearer"})
    return token


_SCOPE_DENIED = {
    "read": "this token cannot read",
    "control": "this token cannot use controls",
    "funding": "this token cannot move money",
}


class Authorizer:
    """
    Turns a bearer token into a :class:`Principal` (device first, then the
    legacy env tokens) and builds FastAPI dependencies that enforce a scope.

    * no token / unknown or revoked token → 401
    * known token without the scope        → 403
    """

    def __init__(self, registry: DeviceRegistry | None, *, read_token: str | None = None,
                 control_token: str | None = None, funding_token: str | None = None) -> None:
        self.registry = registry
        self._legacy: list[tuple[str, Principal]] = []
        for tok, label, scopes in (
            (read_token, "legacy-read", {"read"}),
            (control_token, "legacy-control", {"read", "control"}),
            (funding_token, "legacy-funding", {"read", "funding"}),
        ):
            if tok:
                self._legacy.append((tok, Principal("legacy", label, frozenset(scopes))))

    @classmethod
    def from_settings(cls, settings: ApiSettings, registry: DeviceRegistry | None) -> Authorizer:
        return cls(registry, read_token=settings.token, control_token=settings.control_token,
                   funding_token=settings.funding_token)

    def authenticate(self, token: str, client: str | None = None) -> Principal | None:
        if self.registry is not None:
            device = self.registry.authenticate(token, client)
            if device is not None:
                return Principal("device", device.name, device.scopes, device.device_id)
        match: Principal | None = None
        for legacy_token, principal in self._legacy:
            # Check every legacy token so timing doesn't say which one matched.
            if secrets.compare_digest(token.encode(), legacy_token.encode()):
                match = principal
        return match

    def scope_enabled(self, scope: str) -> bool:
        """True if any credential (legacy token or active device) holds ``scope``.
        Use for ``controls_enabled`` in /status."""
        if any(p.has(scope) for _, p in self._legacy):
            return True
        return self.registry is not None and self.registry.has_active_scope(scope)

    def principal(self, request: Request) -> Principal:
        token = _bearer(request)
        client = request.client.host if request.client else None
        who = self.authenticate(token, caller_key(client, request.headers))
        if who is None:
            logger.warning(f"API: bad token from {client or '?'}")
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid token",
                                headers={"WWW-Authenticate": "Bearer"})
        request.state.principal = who
        return who

    def require_scope(self, scope: Scope, *, available: Callable[[], bool] | None = None,
                      unavailable_detail: str = "this feature is disabled on this server",
                      ) -> Callable[[Request], Principal]:
        """
        FastAPI dependency factory. ``available`` lets a route stay off when the
        server lacks the feature (e.g. no funding service): 403 before any token check.
        The dependency returns the Principal, so routes can audit who acted.
        """
        if scope not in SCOPES:
            raise ValueError(f"unknown scope {scope!r}")

        def dependency(request: Request) -> Principal:
            if available is not None and not available():
                raise HTTPException(status.HTTP_403_FORBIDDEN, unavailable_detail)
            who = self.principal(request)
            if not who.has(scope):
                logger.warning(f"API: {who.label} tried a {scope} route without the scope")
                raise HTTPException(status.HTTP_403_FORBIDDEN, _SCOPE_DENIED[scope])
            return who

        dependency.__name__ = f"require_{scope}"
        return dependency


def warn_legacy_tokens(settings: ApiSettings) -> list[str]:
    """Log one deprecation warning per legacy env token in use; returns their names."""
    from trading_ai.api.config import CONTROL_TOKEN_ENV_VAR, FUNDING_TOKEN_ENV_VAR, TOKEN_ENV_VAR

    used = [name for name, tok in ((TOKEN_ENV_VAR, settings.token),
                                   (CONTROL_TOKEN_ENV_VAR, settings.control_token),
                                   (FUNDING_TOKEN_ENV_VAR, settings.funding_token)) if tok]
    for name in used:
        logger.warning(f"{name} is a shared legacy token and will be removed in a later "
                       "release. Pair each phone with `trading-ai pair` instead, then delete "
                       f"{name} from .env.")
    return used


# ── pairing failure limit ─────────────────────────────────────

class PairingLimiter:
    """
    Global cap on wrong pairing codes: after ``max_failures`` in ``window``
    seconds, /pair answers 429 for everyone until the window clears. Global
    rather than per caller because behind `tailscale serve` every caller can
    look the same, and a 50-bit code only needs a small guess budget to be safe.
    """

    def __init__(self, max_failures: int = 5, window: float = 300.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.max_failures = max_failures
        self.window = window
        self._clock = clock
        self._failures: list[float] = []
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        self._failures = [t for t in self._failures if now - t < self.window]

    def retry_after(self) -> float:
        with self._lock:
            now = self._clock()
            self._prune(now)
            if len(self._failures) < self.max_failures:
                return 0.0
            return max(1.0, self.window - (now - self._failures[0]))

    def record_failure(self) -> None:
        with self._lock:
            now = self._clock()
            self._prune(now)
            self._failures.append(now)


# ── HTTP schemas and router ───────────────────────────────────

class PairIn(BaseModel):
    code: str = Field(min_length=6, max_length=32)


class PairOut(BaseModel):
    device_id: str
    name: str
    scopes: list[str]
    token: str                 # shown once; the phone stores it in the Keystore


class DeviceOut(BaseModel):
    device_id: str
    name: str
    scopes: list[str]
    created_at: datetime
    last_seen_at: datetime | None
    current: bool = False      # true for the device making the request

    @classmethod
    def build(cls, d: Device, current_id: str | None) -> DeviceOut:
        return cls(device_id=d.device_id, name=d.name, scopes=format_scopes(d.scopes).split(","),
                   created_at=d.created_at, last_seen_at=d.last_seen_at,
                   current=d.device_id == current_id)


def devices_router(registry: DeviceRegistry, authz: Authorizer, *,
                   notifier: Notifier | None = None, audit: AuditLog | None = None,
                   limiter: PairingLimiter | None = None) -> APIRouter:
    """
    POST   /api/v1/pair            code → device token (no bearer token)
    GET    /api/v1/devices         list active devices                     [read]
    DELETE /api/v1/devices/{id}    revoke: the device itself, or a control-scope credential
    """
    router = APIRouter(prefix="/api/v1")
    limit = limiter or PairingLimiter()
    read = authz.require_scope("read")

    def _client(request: Request) -> str:
        return caller_key(request.client.host if request.client else None, request.headers)

    def _audit(action: str, result: str, request: Request, target: str | None = None,
               **detail: object) -> None:
        if audit is not None:
            audit.record("phone-pairing", action, result, target=target,
                         client=_client(request), **detail)

    def _notify(device: Device) -> None:
        if notifier is None:
            return
        from trading_ai.notify.base import Alert

        funding = "funding" in device.scopes
        try:
            notifier.send(Alert(
                title="New phone paired" + (" WITH MONEY ACCESS" if funding else ""),
                message=f"{device.name} ({format_scopes(device.scopes)}). "
                        "Not you? Run: trading-ai devices revoke " + device.device_id,
                priority="urgent" if funding else "high",
                tags=("iphone", "warning") if funding else ("iphone",),
                kind="pairing"))
        except Exception as exc:  # noqa: BLE001 - an alert failure must not undo the pairing
            logger.error(f"devices: pairing alert failed: {exc}")

    @router.post("/pair", response_model=PairOut, status_code=status.HTTP_201_CREATED)
    def pair(body: PairIn, request: Request) -> PairOut:
        wait = limit.retry_after()
        if wait > 0:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                                "too many wrong pairing codes; try again later",
                                headers={"Retry-After": str(int(wait + 0.999))})
        try:
            device, token = registry.redeem(body.code, _client(request))
        except DeviceError as exc:
            limit.record_failure()
            _audit("device.pair", "denied", request)
            logger.warning(f"API: wrong pairing code from {_client(request)}")
            raise HTTPException(exc.http_status, exc.message) from exc
        logger.info(f"API: paired {device.device_id} ({device.name}, "
                    f"{format_scopes(device.scopes)})")
        _audit("device.pair", "ok", request, target=device.device_id,
               name=device.name, scopes=format_scopes(device.scopes))
        _notify(device)
        return PairOut(device_id=device.device_id, name=device.name,
                       scopes=format_scopes(device.scopes).split(","), token=token)

    @router.get("/devices", response_model=list[DeviceOut])
    def list_devices(request: Request) -> list[DeviceOut]:
        who = read(request)
        return [DeviceOut.build(d, who.device_id) for d in registry.list()]

    @router.delete("/devices/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
    def revoke_device(device_id: str, request: Request) -> None:
        who = read(request)
        if who.device_id != device_id and not who.has("control"):
            raise HTTPException(status.HTTP_403_FORBIDDEN,
                                "only the device itself or a control credential can remove it")
        if not registry.revoke(device_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such active device")
        _audit("device.revoke", "ok", request, target=device_id, by=who.label)
        logger.info(f"API: {who.label} revoked {device_id}")

    return router
