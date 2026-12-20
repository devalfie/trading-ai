"""
trading_ai.dashboard.auth
=========================
Login gate for the web dashboard. Nothing is served, including Dash's own
callback endpoints and assets, until the browser has logged in.

Secret: ``TRADING_DASHBOARD_PASSWORD``, else the phone read token
``TRADING_API_TOKEN``. With neither set a random one-time password is made at
startup and printed to the terminal (never logged).

* signed, HttpOnly, SameSite=Strict session cookie; key is random per process,
  so restarting the dashboard logs everyone out
* CSRF token on the login and logout forms
* failed-login lockout per client (and a global cap) against guessing
* strict security headers and ``Cache-Control: no-store`` on every response
"""

from __future__ import annotations

import hashlib
import hmac
import html
import os
import secrets
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

if TYPE_CHECKING:
    from flask import Flask

PASSWORD_ENV = "TRADING_DASHBOARD_PASSWORD"
TOKEN_ENV = "TRADING_API_TOKEN"
SECURE_COOKIE_ENV = "TRADING_DASHBOARD_SECURE_COOKIE"   # set to 1 behind HTTPS
MIN_PASSWORD_LEN = 12

LOGIN_PATH = "/login"
LOGOUT_PATH = "/logout"
HEALTH_PATH = "/healthz"

CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
       "script-src 'self' 'unsafe-inline' 'unsafe-eval'; connect-src 'self'; "
       "font-src 'self' data:; frame-ancestors 'none'; form-action 'self'; base-uri 'none'")


# ── failed-login lockout ─────────────────────────────────────

@dataclass
class LoginLimiter:
    """``max_failures`` within ``window`` seconds blocks that client for ``block`` seconds."""
    max_failures: int = 5
    window: float = 600.0
    block: float = 900.0
    global_max: int = 50          # all clients together, same window: slows distributed guessing
    clock: Any = time.monotonic
    _fails: dict[str, deque[float]] = field(default_factory=dict)
    _all: deque[float] = field(default_factory=deque)
    _blocked: dict[str, float] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def retry_after(self, client: str) -> int:
        """Seconds the client must wait, 0 if it may try now."""
        now = self.clock()
        with self._lock:
            self._prune(now)
            until = self._blocked.get(client, 0.0)
            if until > now:
                return int(until - now) + 1
            if len(self._all) >= self.global_max:
                return int(self._all[0] + self.window - now) + 1
            return 0

    def failure(self, client: str) -> None:
        now = self.clock()
        with self._lock:
            self._prune(now)
            q = self._fails.setdefault(client, deque())
            q.append(now)
            self._all.append(now)
            if len(q) >= self.max_failures:
                self._blocked[client] = now + self.block
                q.clear()

    def success(self, client: str) -> None:
        with self._lock:
            self._fails.pop(client, None)

    def _prune(self, now: float) -> None:
        cutoff = now - self.window
        while self._all and self._all[0] < cutoff:
            self._all.popleft()
        for key in list(self._fails):
            q = self._fails[key]
            while q and q[0] < cutoff:
                q.popleft()
            if not q:
                del self._fails[key]
        for key in [k for k, until in self._blocked.items() if until <= now]:
            del self._blocked[key]


# ── secret resolution ────────────────────────────────────────

@dataclass(frozen=True)
class DashboardSecret:
    value: str
    source: str            # "password" | "read token" | "generated"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None, announce: bool = True) -> DashboardSecret:
        env = dict(os.environ) if env is None else env
        pw = (env.get(PASSWORD_ENV) or "").strip()
        if pw:
            if len(pw) < MIN_PASSWORD_LEN and announce:
                print(f"⚠  {PASSWORD_ENV} is shorter than {MIN_PASSWORD_LEN} characters; "
                      "use a longer one.", file=sys.stderr)
            return cls(pw, "password")
        token = (env.get(TOKEN_ENV) or "").strip()
        if token:
            return cls(token, "read token")
        generated = secrets.token_urlsafe(18)
        if announce:
            # stderr only: a one-time secret must not end up in log files
            print(f"\n🔑 Dashboard one-time password (set {PASSWORD_ENV} to choose your own):\n"
                  f"   {generated}\n", file=sys.stderr)
        return cls(generated, "generated")

    def hint(self) -> str:
        return {"password": f"the dashboard password ({PASSWORD_ENV})",
                "read token": f"your phone read token ({TOKEN_ENV})",
                "generated": "the one-time password printed in the terminal"}[self.source]


# ── Flask wiring ─────────────────────────────────────────────

def _safe_next(target: str | None) -> str:
    """Only same-site relative paths; anything else goes to /."""
    if not target or not target.startswith("/") or target.startswith("//") or "\\" in target:
        return "/"
    return target


def _login_page(csrf: str, next_url: str, hint: str, error: str = "") -> str:
    err = f'<p class="err" role="alert">{html.escape(error)}</p>' if error else ""
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Trading AI · Sign in</title>
<style>
body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#0b0f17;
color:#d6dde8;font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}}
form{{width:min(340px,90vw);background:#121826;border:1px solid #232c3d;border-radius:12px;
padding:28px}}
h1{{font-size:18px;margin:0 0 4px}} p{{margin:0 0 18px;color:#8592a6;font-size:13px}}
label{{display:block;font-size:13px;margin-bottom:6px}}
input[type=password]{{box-sizing:border-box;width:100%;padding:10px 12px;border-radius:8px;
border:1px solid #2e3a50;background:#0b0f17;color:#d6dde8;font-size:15px}}
button{{margin-top:16px;width:100%;padding:10px;border:0;border-radius:8px;
background:#3b82f6;color:#fff;font-weight:600;font-size:15px;cursor:pointer}}
.err{{color:#f87171;margin:12px 0 0}}
</style></head><body>
<form method="post" action="{LOGIN_PATH}" autocomplete="off">
<h1>Trading AI</h1><p>Private dashboard. Sign in with {html.escape(hint)}.</p>
<label for="secret">Password</label>
<input id="secret" name="secret" type="password" required autofocus>
<input type="hidden" name="csrf" value="{html.escape(csrf)}">
<input type="hidden" name="next" value="{html.escape(next_url)}">
<button type="submit">Sign in</button>{err}
</form></body></html>"""


class DashboardAuth:
    def __init__(self, secret: DashboardSecret, *, session_hours: float = 12.0,
                 limiter: LoginLimiter | None = None, secure_cookie: bool | None = None) -> None:
        self.secret = secret
        self.session_seconds = int(session_hours * 3600)
        self.limiter = limiter or LoginLimiter()
        if secure_cookie is None:
            secure_cookie = os.environ.get(SECURE_COOKIE_ENV, "").strip() in ("1", "true", "yes")
        self.secure_cookie = secure_cookie
        self._key = secrets.token_bytes(32)
        # Bound into each session so a changed secret can't reuse old cookies.
        self._fingerprint = hmac.new(self._key, secret.value.encode(), hashlib.sha256).hexdigest()

    def check(self, candidate: str) -> bool:
        return hmac.compare_digest(candidate.encode(), self.secret.value.encode())

    @staticmethod
    def client_id(request: Any) -> str:
        """Tailscale identity when proxied by ``tailscale serve`` on loopback, else the peer IP."""
        peer = request.remote_addr or "?"
        if peer in ("127.0.0.1", "::1"):
            who = request.headers.get("Tailscale-User-Login")
            if who:
                return f"ts:{who}"
        return peer

    @staticmethod
    def csrf_token() -> str:
        """This browser session's CSRF token (inside a Flask request)."""
        from flask import session
        tok = session.get("csrf")
        if not tok:
            tok = secrets.token_urlsafe(24)
            session["csrf"] = tok
        return str(tok)

    def install(self, server: Flask) -> None:
        """Gate every route of a Flask app (Dash's ``app.server``)."""
        from flask import Response, redirect, request, session

        server.secret_key = self._key
        server.config.update(
            SESSION_COOKIE_NAME="tai_dash",
            SESSION_COOKIE_HTTPONLY=True,
            SESSION_COOKIE_SAMESITE="Strict",
            SESSION_COOKIE_SECURE=self.secure_cookie,
            PERMANENT_SESSION_LIFETIME=self.session_seconds,
        )

        csrf_token = self.csrf_token

        def authed() -> bool:
            if session.get("fp") != self._fingerprint:
                return False
            return float(session.get("exp", 0)) > time.time()

        def page(body: str, code: int = 200) -> Any:
            return Response(body, status=code, mimetype="text/html")

        @server.before_request
        def _gate() -> Any:
            path = request.path
            if path in (LOGIN_PATH, HEALTH_PATH):
                return None
            if path == LOGOUT_PATH and request.method == "POST":
                return None
            if authed():
                return None
            if request.method == "GET" and not path.startswith("/_dash"):
                return redirect(f"{LOGIN_PATH}?next={quote(path)}")
            return Response('{"error":"login required"}', status=401,
                            mimetype="application/json")

        @server.route(HEALTH_PATH)
        def _health() -> Any:
            return {"status": "ok"}

        @server.route(LOGIN_PATH, methods=["GET", "POST"])
        def _login() -> Any:
            if request.method == "GET":
                if authed():
                    return redirect(_safe_next(request.args.get("next")))
                return page(_login_page(csrf_token(), _safe_next(request.args.get("next")),
                                        self.secret.hint()))
            client = self.client_id(request)
            next_url = _safe_next(request.form.get("next"))
            wait = self.limiter.retry_after(client)
            if wait:
                resp = page(_login_page(csrf_token(), next_url, self.secret.hint(),
                                        f"Too many attempts. Try again in {wait // 60 + 1} min."),
                            429)
                resp.headers["Retry-After"] = str(wait)
                return resp
            sent_csrf = request.form.get("csrf", "")
            if not sent_csrf or not hmac.compare_digest(sent_csrf, session.get("csrf", "")):
                return page(_login_page(csrf_token(), next_url, self.secret.hint(),
                                        "Your session expired. Please try again."), 400)
            if not self.check(request.form.get("secret", "")):
                self.limiter.failure(client)
                return page(_login_page(csrf_token(), next_url, self.secret.hint(),
                                        "Wrong password."), 401)
            self.limiter.success(client)
            session.clear()
            session.permanent = True
            session["fp"] = self._fingerprint
            session["exp"] = time.time() + self.session_seconds
            session["csrf"] = secrets.token_urlsafe(24)   # new token after login
            return redirect(next_url)

        @server.route(LOGOUT_PATH, methods=["POST"])
        def _logout() -> Any:
            sent = request.form.get("csrf", "")
            if sent and hmac.compare_digest(sent, session.get("csrf", "")):
                session.clear()
            return redirect(LOGIN_PATH)

        @server.after_request
        def _headers(resp: Any) -> Any:
            h = resp.headers
            h["Cache-Control"] = "no-store"
            h["X-Content-Type-Options"] = "nosniff"
            h["X-Frame-Options"] = "DENY"
            h["Referrer-Policy"] = "no-referrer"
            h["Content-Security-Policy"] = CSP
            h.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
            return resp

