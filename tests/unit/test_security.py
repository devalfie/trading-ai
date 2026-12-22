"""
tests/unit/test_security.py
===========================
API hardening: failed-auth lockout, write rate limit, body cap, headers,
caller identity behind tailscale serve, and atomic token rotation.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from trading_ai.api.app import create_app
from trading_ai.api.config import ApiSettings
from trading_ai.api.security import (
    AuthFailureTracker,
    RateLimiter,
    SecuritySettings,
    caller_key,
    install_security,
    rotate_token,
)
from trading_ai.brokers.paper import PaperBroker
from trading_ai.core.models import TimeFrame
from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig

READ = "r" * 40
CONTROL = "c" * 40


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def engine() -> DecisionEngine:
    b = PaperBroker(initial_capital=100_000.0)
    b.connect()
    return DecisionEngine(broker=b, signal_generators={},
                          config=EngineConfig(primary_timeframe=TimeFrame.D1),
                          initial_capital=100_000.0)


def _client(engine: DecisionEngine, clock: FakeClock, **sec: object) -> TestClient:
    settings = ApiSettings(token=READ, control_token=CONTROL)
    app = create_app(engine, settings)
    defaults: dict[str, object] = dict(max_failures=3, window_seconds=60, lockout_seconds=120,
                                       write_per_minute=60, write_burst=2, max_body_bytes=1024)
    defaults.update(sec)
    install_security(app, settings, SecuritySettings(**defaults), clock=clock)  # type: ignore[arg-type]
    return TestClient(app, client=("127.0.0.1", 50000))


def _h(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ── tracker / limiter units ──────────────────────────────────

def test_tracker_locks_after_max_failures_and_expires() -> None:
    clock = FakeClock()
    t = AuthFailureTracker(max_failures=3, window_seconds=60, lockout_seconds=100, clock=clock)
    assert not t.record_failure("a")
    assert not t.record_failure("a")
    assert t.record_failure("a")
    assert t.is_blocked("a") and not t.is_blocked("b")
    clock.t += 99
    assert t.retry_after("a") == pytest.approx(1)
    clock.t += 2
    assert not t.is_blocked("a")


def test_tracker_window_slides() -> None:
    clock = FakeClock()
    t = AuthFailureTracker(max_failures=3, window_seconds=60, lockout_seconds=100, clock=clock)
    t.record_failure("a")
    t.record_failure("a")
    clock.t += 61  # first two aged out
    assert not t.record_failure("a")
    assert t.failures("a") == 1


def test_tracker_success_clears_count() -> None:
    t = AuthFailureTracker(max_failures=3, clock=FakeClock())
    t.record_failure("a")
    t.record_failure("a")
    t.record_success("a")
    assert not t.record_failure("a")


def test_tracker_memory_bounded() -> None:
    t = AuthFailureTracker(max_failures=5, max_tracked=10, clock=FakeClock())
    for i in range(100):
        t.record_failure(f"ip{i}")
    assert len(t._failures) <= 10


def test_rate_limiter_bucket() -> None:
    clock = FakeClock()
    r = RateLimiter(rate_per_minute=60, burst=2, clock=clock)
    assert r.allow("k") and r.allow("k")
    wait = r.acquire("k")
    assert wait == pytest.approx(1.0)
    assert r.allow("other")
    clock.t += 1.0
    assert r.allow("k")


# ── caller identity ──────────────────────────────────────────

def test_caller_key_rules() -> None:
    assert caller_key("100.64.1.2", {"tailscale-user-login": "x@y"}) == "ip:100.64.1.2"
    assert caller_key("127.0.0.1", {"tailscale-user-login": "Me@Example.com"}) == "ts:me@example.com"
    assert caller_key("127.0.0.1", {"x-forwarded-for": "6.6.6.6, 100.64.0.9"}) == "ip:100.64.0.9"
    assert caller_key("::1", {}) == "ip:::1"
    assert caller_key(None, {}) == "ip:unknown"


# ── middleware ───────────────────────────────────────────────

def test_lockout_after_bad_tokens_blocks_even_good_token(engine: DecisionEngine) -> None:
    clock = FakeClock()
    c = _client(engine, clock)
    for _ in range(3):
        assert c.get("/api/v1/account", headers=_h("x" * 40)).status_code == 401
    r = c.get("/api/v1/account", headers=_h(READ))
    assert r.status_code == 429
    assert int(r.headers["retry-after"]) == 120
    clock.t += 121
    assert c.get("/api/v1/account", headers=_h(READ)).status_code == 200


def test_wrong_privilege_counts_as_failure(engine: DecisionEngine) -> None:
    c = _client(engine, FakeClock(), write_burst=10)
    for _ in range(3):  # read token guessing at controls
        assert c.post("/api/v1/control/pause", headers=_h(READ)).status_code == 403
    assert c.get("/api/v1/status", headers=_h(READ)).status_code == 429


def test_lockout_is_per_tailscale_user(engine: DecisionEngine) -> None:
    c = _client(engine, FakeClock())
    bad = {**_h("x" * 40), "Tailscale-User-Login": "intruder@example.com"}
    for _ in range(3):
        c.get("/api/v1/account", headers=bad)
    good = {**_h(READ), "Tailscale-User-Login": "owner@example.com"}
    assert c.get("/api/v1/account", headers=good).status_code == 200
    assert c.get("/api/v1/account", headers={**good, "Tailscale-User-Login":
                                             "intruder@example.com"}).status_code == 429


def test_success_resets_failures(engine: DecisionEngine) -> None:
    c = _client(engine, FakeClock())
    for _ in range(2):
        c.get("/api/v1/account", headers=_h("x" * 40))
    assert c.get("/api/v1/account", headers=_h(READ)).status_code == 200
    for _ in range(2):
        c.get("/api/v1/account", headers=_h("x" * 40))
    assert c.get("/api/v1/account", headers=_h(READ)).status_code == 200


def test_health_routes_not_counted(engine: DecisionEngine) -> None:
    c = _client(engine, FakeClock())
    for _ in range(5):
        c.get("/healthz")
    assert c.get("/api/v1/account", headers=_h(READ)).status_code == 200


def test_write_rate_limit_per_token(engine: DecisionEngine) -> None:
    clock = FakeClock()
    c = _client(engine, clock)
    assert c.post("/api/v1/control/pause", headers=_h(CONTROL), json={}).status_code == 200
    assert c.post("/api/v1/control/resume", headers=_h(CONTROL)).status_code == 200
    r = c.post("/api/v1/control/pause", headers=_h(CONTROL), json={})
    assert r.status_code == 429 and "retry-after" in r.headers
    # reads are never rate limited
    assert c.get("/api/v1/status", headers=_h(READ)).status_code == 200
    clock.t += 1.0
    assert c.post("/api/v1/control/pause", headers=_h(CONTROL), json={}).status_code == 200


def test_large_body_rejected(engine: DecisionEngine) -> None:
    c = _client(engine, FakeClock())
    r = c.post("/api/v1/control/pause", headers=_h(CONTROL),
               json={"reason": "x" * 5000})
    assert r.status_code == 413
    assert not engine.is_paused


def test_chunked_large_body_rejected(engine: DecisionEngine) -> None:
    c = _client(engine, FakeClock())

    def gen():  # type: ignore[no-untyped-def]
        yield b'{"reason": "'
        for _ in range(10):
            yield b"x" * 500
        yield b'"}'

    r = c.post("/api/v1/control/pause",
               headers={**_h(CONTROL), "content-type": "application/json"}, content=gen())
    assert r.status_code == 413
    assert not engine.is_paused


def test_security_headers_on_every_response(engine: DecisionEngine) -> None:
    c = _client(engine, FakeClock())
    for r in (c.get("/api/v1/account", headers=_h(READ)),
              c.get("/api/v1/account"), c.get("/healthz")):
        assert r.headers["cache-control"] == "no-store"
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["x-frame-options"] == "DENY"
        assert "default-src 'none'" in r.headers["content-security-policy"]


def test_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRADING_API_LOCKOUT_MAX_FAILURES", "5")
    monkeypatch.setenv("TRADING_API_WRITE_RATE_PER_MINUTE", "12")
    s = SecuritySettings.from_env()
    assert s.max_failures == 5 and s.write_per_minute == 12
    monkeypatch.setenv("TRADING_API_LOCKOUT_SECONDS", "abc")
    with pytest.raises(ValueError):
        SecuritySettings.from_env()


# ── token rotation ───────────────────────────────────────────

def test_rotate_replaces_in_place_and_keeps_rest(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("# my settings\nTRADING_API_TOKEN=old-token-value\n"
                   "TRADING_API_PORT=8765\nexport TRADING_API_TOKEN=dupe\n")
    new = rotate_token(env, "TRADING_API_TOKEN")
    text = env.read_text()
    assert f"TRADING_API_TOKEN={new}\n" in text
    assert "old-token-value" not in text and "dupe" not in text
    assert text.startswith("# my settings\n") and "TRADING_API_PORT=8765" in text
    assert len(new) >= 32
    if sys.platform != "win32":   # Windows has no POSIX modes; install.ps1 sets ACLs
        assert stat.S_IMODE(os.stat(env).st_mode) == 0o600
    assert not list(tmp_path.glob(".env.*.tmp"))


def test_rotate_appends_missing_var_and_creates_file(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("TRADING_API_TOKEN=abc")  # no trailing newline
    new = rotate_token(env, "TRADING_API_FUNDING_TOKEN")
    assert env.read_text() == f"TRADING_API_TOKEN=abc\nTRADING_API_FUNDING_TOKEN={new}\n"
    fresh = tmp_path / "new.env"
    tok = rotate_token(fresh, "TRADING_API_CONTROL_TOKEN")
    assert fresh.read_text() == f"TRADING_API_CONTROL_TOKEN={tok}\n"


def test_rotate_refuses_other_vars(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        rotate_token(tmp_path / ".env", "ALPACA_SECRET_KEY")
