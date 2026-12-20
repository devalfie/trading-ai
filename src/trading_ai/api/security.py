"""
trading_ai.api.security
=======================
Brute-force resistance and response hardening for the private phone API.

Entry point for the app factory::

    from trading_ai.api.security import install_security
    app = create_app(engine, settings, ...)
    install_security(app, settings)          # reads TRADING_API_* limits from env

What it adds (all pure Python, no new dependencies):

* **Failed-auth lockout** — every 401/403 from an ``/api/`` route counts as a
  failure for the caller. ``max_failures`` failures inside ``window`` seconds
  blocks that caller for ``lockout`` seconds (answers 429 + ``Retry-After``),
  so a leaked-but-wrong or guessed token can't be brute-forced.
* **Write rate limit** — POST/PUT/PATCH/DELETE under ``/api/`` are limited per
  bearer token (token bucket), so a stolen control or funding token can't
  hammer the engine or the funding service.
* **Body size cap** — write requests larger than ``max_body_bytes`` get 413.
* **Security headers** on every response: ``Cache-Control: no-store`` (balances
  never land in a proxy or phone cache), ``nosniff``, ``no-referrer``,
  ``DENY`` framing and a deny-all CSP (the API serves JSON only).

Who is "the caller"? ``tailscale serve`` proxies the phone's HTTPS requests to
127.0.0.1, so every request looks like it comes from loopback. When the peer is
loopback we therefore prefer, in order: the ``Tailscale-User-Login`` header
(Serve strips client-supplied copies, so it can't be spoofed through Serve),
then the right-most ``X-Forwarded-For`` entry (the one the nearest proxy
added), then the peer address. A non-loopback peer is always keyed on its own
address and its headers are ignored.

Token rotation helper: :func:`rotate_token` writes a fresh token into ``.env``
atomically; the CLI command prints it once.
"""

from __future__ import annotations

import contextlib
import hashlib
import ipaddress
import math
import os
import re
import secrets
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, MutableMapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

from trading_ai.api.config import (
    CONTROL_TOKEN_ENV_VAR,
    FUNDING_TOKEN_ENV_VAR,
    TOKEN_ENV_VAR,
    generate_token,
)

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    from trading_ai.api.config import ApiSettings

Clock = Callable[[], float]

WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
ROTATABLE_VARS = (TOKEN_ENV_VAR, CONTROL_TOKEN_ENV_VAR, FUNDING_TOKEN_ENV_VAR)

SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"cache-control", b"no-store"),
    (b"pragma", b"no-cache"),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"x-frame-options", b"DENY"),
    (b"content-security-policy", b"default-src 'none'; frame-ancestors 'none'"),
)


# ── settings ─────────────────────────────────────────────────

def _env_number(name: str, default: float, minimum: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum:g}, got {raw!r}")
    return value


@dataclass(frozen=True)
class SecuritySettings:
    """
    max_failures      — failed auth attempts allowed per caller inside ``window_seconds``.
    window_seconds    — sliding window for counting failures.
    lockout_seconds   — how long a caller is blocked after too many failures.
    write_per_minute  — sustained write requests per token per minute.
    write_burst       — writes a token may make back-to-back before the rate applies.
    max_body_bytes    — largest request body accepted on write routes.
    max_tracked       — memory bound: callers/tokens tracked at once.
    """
    max_failures: int = 10
    window_seconds: float = 600.0
    lockout_seconds: float = 900.0
    write_per_minute: float = 30.0
    write_burst: int = 10
    max_body_bytes: int = 16 * 1024
    max_tracked: int = 10_000

    @classmethod
    def from_env(cls) -> SecuritySettings:
        d = cls()
        return cls(
            max_failures=int(_env_number("TRADING_API_LOCKOUT_MAX_FAILURES", d.max_failures, 1)),
            window_seconds=_env_number("TRADING_API_LOCKOUT_WINDOW_SECONDS", d.window_seconds, 1),
            lockout_seconds=_env_number("TRADING_API_LOCKOUT_SECONDS", d.lockout_seconds, 1),
            write_per_minute=_env_number("TRADING_API_WRITE_RATE_PER_MINUTE",
                                         d.write_per_minute, 1),
            write_burst=int(_env_number("TRADING_API_WRITE_BURST", d.write_burst, 1)),
            max_body_bytes=int(_env_number("TRADING_API_MAX_BODY_BYTES", d.max_body_bytes, 256)),
        )


# ── failed-auth lockout ──────────────────────────────────────

class AuthFailureTracker:
    """
    Counts failed auth attempts per caller key and blocks noisy callers.

    Thread-safe; ``clock`` is injectable for tests. Memory is bounded by
    ``max_tracked`` (oldest entries are evicted first).
    """

    def __init__(self, max_failures: int = 10, window_seconds: float = 600.0,
                 lockout_seconds: float = 900.0, max_tracked: int = 10_000,
                 clock: Clock = time.monotonic) -> None:
        if max_failures < 1:
            raise ValueError("max_failures must be >= 1")
        self.max_failures = max_failures
        self.window = window_seconds
        self.lockout = lockout_seconds
        self.max_tracked = max_tracked
        self._clock = clock
        self._failures: dict[str, deque[float]] = {}
        self._blocked_until: dict[str, float] = {}
        self._lock = threading.Lock()

    def retry_after(self, key: str) -> float:
        """Seconds the caller must still wait; 0 if not blocked."""
        now = self._clock()
        with self._lock:
            until = self._blocked_until.get(key)
            if until is None:
                return 0.0
            if until <= now:
                del self._blocked_until[key]
                return 0.0
            return until - now

    def is_blocked(self, key: str) -> bool:
        return self.retry_after(key) > 0

    def record_failure(self, key: str) -> bool:
        """Record one failure. Returns True if this failure started a lockout."""
        now = self._clock()
        with self._lock:
            hits = self._failures.get(key)
            if hits is None:
                self._evict_if_full(now)
                hits = self._failures[key] = deque()
            hits.append(now)
            while hits and hits[0] <= now - self.window:
                hits.popleft()
            if len(hits) >= self.max_failures:
                self._blocked_until[key] = now + self.lockout
                hits.clear()
                return True
            return False

    def record_success(self, key: str) -> None:
        """A correct token clears the caller's failure count (not an active block)."""
        with self._lock:
            self._failures.pop(key, None)

    def failures(self, key: str) -> int:
        now = self._clock()
        with self._lock:
            hits = self._failures.get(key, ())
            return sum(1 for t in hits if t > now - self.window)

    def _evict_if_full(self, now: float) -> None:
        if len(self._failures) < self.max_tracked:
            return
        # Drop callers whose failures have all aged out, then the oldest ones.
        stale = [k for k, h in self._failures.items() if not h or h[-1] <= now - self.window]
        for k in stale:
            del self._failures[k]
        while len(self._failures) >= self.max_tracked:
            self._failures.pop(next(iter(self._failures)))
        for k in [k for k, until in self._blocked_until.items() if until <= now]:
            del self._blocked_until[k]


# ── rate limiter ─────────────────────────────────────────────

class RateLimiter:
    """
    Token-bucket limiter keyed by an opaque string. ``rate_per_minute`` is the
    sustained rate, ``burst`` the bucket size. Thread-safe; clock injectable.
    """

    def __init__(self, rate_per_minute: float, burst: int, max_tracked: int = 10_000,
                 clock: Clock = time.monotonic) -> None:
        if rate_per_minute <= 0 or burst < 1:
            raise ValueError("rate_per_minute must be > 0 and burst >= 1")
        self.rate = rate_per_minute / 60.0
        self.burst = float(burst)
        self.max_tracked = max_tracked
        self._clock = clock
        self._buckets: dict[str, tuple[float, float]] = {}  # key -> (tokens, last)
        self._lock = threading.Lock()

    def acquire(self, key: str) -> float:
        """Take one token. Returns 0 if allowed, else seconds until one is free."""
        now = self._clock()
        with self._lock:
            tokens, last = self._buckets.get(key, (self.burst, now))
            tokens = min(self.burst, tokens + (now - last) * self.rate)
            if tokens >= 1.0:
                if key not in self._buckets and len(self._buckets) >= self.max_tracked:
                    self._buckets.pop(next(iter(self._buckets)))
                self._buckets[key] = (tokens - 1.0, now)
                return 0.0
            self._buckets[key] = (tokens, now)
            return (1.0 - tokens) / self.rate

    def allow(self, key: str) -> bool:
        return self.acquire(key) == 0.0


# ── caller identity ──────────────────────────────────────────

def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return host == "localhost"
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return addr.is_loopback


def caller_key(peer: str | None, headers: MutableMapping[str, str] | Any) -> str:
    """
    Stable identity for lockout purposes. See module docstring for the rules;
    headers are only trusted when the TCP peer is loopback (i.e. a local
    reverse proxy such as ``tailscale serve``).
    """
    if _is_loopback(peer):
        login = (headers.get("tailscale-user-login") or "").strip()
        if login:
            return f"ts:{login.lower()}"
        xff = headers.get("x-forwarded-for") or ""
        hops = [h.strip() for h in xff.split(",") if h.strip()]
        if hops:
            return f"ip:{hops[-1]}"
    return f"ip:{peer or 'unknown'}"


def _token_key(authorization: str) -> str | None:
    scheme, _, token = authorization.partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        return None
    # Never keep raw tokens in memory structures or logs: key on a short hash.
    return "tok:" + hashlib.sha256(token.encode()).hexdigest()[:16]


# ── ASGI middleware ──────────────────────────────────────────

class SecurityMiddleware:
    """
    Pure ASGI middleware (no BaseHTTPMiddleware, so streaming and background
    tasks behave normally). Build it with :func:`install_security`.
    """

    def __init__(self, app: ASGIApp, *, tracker: AuthFailureTracker,
                 limiter: RateLimiter, max_body_bytes: int) -> None:
        self.app = app
        self.tracker = tracker
        self.limiter = limiter
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers", [])}
        peer = scope["client"][0] if scope.get("client") else None
        key = caller_key(peer, headers)
        path: str = scope.get("path", "")
        method: str = scope.get("method", "GET").upper()
        is_api = path.startswith("/api/")
        oversize: list[bool] = []

        wait = self.tracker.retry_after(key)
        if wait > 0:
            await _reject(send, 429, "too many failed attempts; try again later", wait)
            return

        if is_api and method in WRITE_METHODS:
            length = headers.get("content-length", "")
            if length.isdigit() and int(length) > self.max_body_bytes:
                await _reject(send, 413, "request body too large")
                return
            tok = _token_key(headers.get("authorization", ""))
            if tok is not None:
                wait = self.limiter.acquire(tok)
                if wait > 0:
                    logger.warning(f"API: write rate limit hit by {key}")
                    await _reject(send, 429, "too many requests; slow down", wait)
                    return
            receive = _limit_body(receive, self.max_body_bytes, oversize)

        status_holder: list[int] = []

        async def send_wrapper(message: Message) -> None:
            if oversize:
                # The body cap tripped while the app read the body. Whatever the
                # app answers (FastAPI turns read errors into 400), send 413.
                if message["type"] == "http.response.start":
                    status_holder.append(413)
                    await _reject(send, 413, "request body too large")
                return
            if message["type"] == "http.response.start":
                status_holder.append(int(message["status"]))
                raw = [(k, v) for k, v in message.get("headers", [])
                       if k.lower() not in {h for h, _ in SECURITY_HEADERS}]
                message = {**message, "headers": raw + list(SECURITY_HEADERS)}
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except _BodyTooLargeError:
            if not status_holder:
                await _reject(send, 413, "request body too large")
            return
        if oversize:
            return

        if is_api and status_holder:
            code = status_holder[0]
            if code in (401, 403):
                if self.tracker.record_failure(key):
                    logger.warning(
                        f"API: {key} locked out for {self.tracker.lockout:.0f}s after "
                        f"{self.tracker.max_failures} failed auth attempts")
            elif code < 400 and headers.get("authorization"):
                self.tracker.record_success(key)


class _BodyTooLargeError(Exception):
    pass


def _limit_body(receive: Receive, limit: int, flag: list[bool]) -> Receive:
    """Wrap ``receive`` so chunked bodies without Content-Length are capped too."""
    seen = 0

    async def wrapped() -> Message:
        nonlocal seen
        message = await receive()
        if message["type"] == "http.request":
            seen += len(message.get("body", b""))
            if seen > limit:
                flag.append(True)
                raise _BodyTooLargeError
        return message

    return wrapped


async def _reject(send: Send, status: int, detail: str, retry_after: float | None = None) -> None:
    body = ('{"detail":"' + detail.replace('"', "'") + '"}').encode()
    headers = [(b"content-type", b"application/json"),
               (b"content-length", str(len(body)).encode()), *SECURITY_HEADERS]
    if retry_after is not None:
        headers.append((b"retry-after", str(max(1, math.ceil(retry_after))).encode()))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


@dataclass
class SecurityGuard:
    """What :func:`install_security` installed, for status endpoints and tests."""
    settings: SecuritySettings
    tracker: AuthFailureTracker
    limiter: RateLimiter


def install_security(app: Any, settings: ApiSettings | None = None,
                     security: SecuritySettings | None = None,
                     clock: Clock = time.monotonic) -> SecurityGuard:
    """
    Add :class:`SecurityMiddleware` to a FastAPI/Starlette app and return the
    guard. Call it once, after ``create_app``. It becomes the outermost
    middleware, so locked-out callers are rejected before any other work.
    ``settings`` is accepted for future per-token policies; limits come from
    ``security`` or, if omitted, from ``TRADING_API_*`` environment variables.
    """
    sec = security or SecuritySettings.from_env()
    tracker = AuthFailureTracker(sec.max_failures, sec.window_seconds,
                                 sec.lockout_seconds, sec.max_tracked, clock)
    limiter = RateLimiter(sec.write_per_minute, sec.write_burst, sec.max_tracked, clock)
    app.add_middleware(SecurityMiddleware, tracker=tracker, limiter=limiter,
                       max_body_bytes=sec.max_body_bytes)
    return SecurityGuard(sec, tracker, limiter)


# ── token rotation ───────────────────────────────────────────

def rotate_token(env_path: str | os.PathLike[str], var: str) -> str:
    """
    Replace ``var`` in the .env file at ``env_path`` with a fresh random token
    and return it (the caller prints it once). The file is rewritten
    atomically (temp file in the same directory + ``os.replace``) with mode
    0600, so a crash never leaves a half-written .env. Other lines, comments
    and ordering are kept; the variable is appended if missing.

    The running server keeps the old token until it is restarted.
    """
    if var not in ROTATABLE_VARS:
        raise ValueError(f"can only rotate {', '.join(ROTATABLE_VARS)}, not {var!r}")
    path = Path(env_path)
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = text.splitlines(keepends=True)

    existing = _read_env_values(lines)
    token = generate_token()
    while any(secrets.compare_digest(token, v) for v in existing.values() if v):
        token = generate_token()  # astronomically unlikely, but tokens must differ

    pattern = re.compile(rf"^(\s*(?:export\s+)?){re.escape(var)}\s*=")
    replaced = False
    out: list[str] = []
    for line in lines:
        m = pattern.match(line)
        if m and not replaced:
            ending = "\n" if line.endswith("\n") else ""
            out.append(f"{m.group(1)}{var}={token}{ending}")
            replaced = True
        elif m:
            continue  # drop duplicate definitions so the new value wins everywhere
        else:
            out.append(line)
    if not replaced:
        if out and not out[-1].endswith("\n"):
            out[-1] += "\n"
        out.append(f"{var}={token}\n")

    directory = path.parent if str(path.parent) else Path(".")
    fd, tmp = tempfile.mkstemp(prefix=".env.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("".join(out))
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise
    return token


def _read_env_values(lines: list[str]) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name, _, value = stripped.removeprefix("export ").partition("=")
        if name.strip() in ROTATABLE_VARS:
            values[name.strip()] = value.strip().strip("'\"")
    return values


__all__ = [
    "AuthFailureTracker",
    "RateLimiter",
    "SecurityGuard",
    "SecurityMiddleware",
    "SecuritySettings",
    "caller_key",
    "install_security",
    "rotate_token",
]
