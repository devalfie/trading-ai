"""Bounded strategy controls: tighten now, loosen after a delay, never above .env ceilings."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from trading_ai.api.devices import Authorizer, DeviceRegistry
from trading_ai.controls import BoundedLimits, ControlsError, LimitOverrideStore
from trading_ai.controls.bounded import MIN_DELAY, apply_to_engine, loosen_delay_from_env
from trading_ai.controls.router import controls_router
from trading_ai.risk.limits import CircuitBreaker, PreTradeGate, TradingLimits

CEIL = TradingLimits(max_order_value=10_000, max_position_value=20_000, max_orders_per_day=100,
                     daily_loss_limit_pct=0.03)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


class Audit:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str | None, dict]] = []

    def record(self, actor, action, result="ok", target=None, **detail):  # type: ignore[no-untyped-def]
        self.rows.append((actor, action, target, detail))


@pytest.fixture
def db():  # type: ignore[no-untyped-def]
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    store = LimitOverrideStore(engine)
    store.create_tables()
    return engine, store


def make(store=None, clock=None, audit=None, seen=None):  # type: ignore[no-untyped-def]
    return BoundedLimits(CEIL, store=store, audit=audit, clock=clock or Clock(),
                         on_change=(seen.append if seen is not None else None))


def test_starts_at_the_env_ceilings() -> None:
    b = make()
    assert b.effective() == CEIL
    assert {d["field"] for d in b.describe()} >= {"max_order_value", "max_drawdown_pct"}


def test_tighten_is_instant_and_audited() -> None:
    audit, seen = Audit(), list[TradingLimits]()
    b = make(audit=audit, seen=seen)
    (r,) = b.request({"max_order_value": 2_500}, actor="device:abc")
    assert r.state == "applied" and r.old == 10_000 and r.new == 2_500
    assert b.effective().max_order_value == 2_500
    assert seen[-1].max_order_value == 2_500
    assert audit.rows[-1][:3] == ("device:abc", "limits.tighten", "max_order_value")


def test_loosen_waits_an_hour_then_applies() -> None:
    clock, audit, seen = Clock(), Audit(), list[TradingLimits]()
    b = make(clock=clock, audit=audit, seen=seen)
    b.request({"max_order_value": 2_000}, actor="me")
    (r,) = b.request({"max_order_value": 8_000}, actor="me")
    assert r.state == "pending" and r.effective_at == clock.now + timedelta(hours=1)
    assert b.effective().max_order_value == 2_000
    clock.now += timedelta(minutes=59)
    assert b.tick() == []
    clock.now += timedelta(minutes=2)
    assert b.tick() == ["max_order_value"]
    assert b.effective().max_order_value == 8_000 and seen[-1].max_order_value == 8_000
    assert audit.rows[-1][1] == "limits.loosen_applied"


def test_tightening_again_cancels_a_pending_loosen() -> None:
    clock = Clock()
    b = make(clock=clock)
    b.request({"max_orders_per_day": 10}, actor="me")
    b.request({"max_orders_per_day": 50}, actor="me")
    (r,) = b.request({"max_orders_per_day": 10}, actor="me")   # same value: still cancels
    assert r.state == "applied"
    clock.now += timedelta(hours=2)
    assert b.tick() == [] and b.effective().max_orders_per_day == 10


def test_cancel_pending() -> None:
    audit = Audit()
    b = make(audit=audit)
    b.request({"daily_loss_limit_pct": 0.01}, actor="me")
    b.request({"daily_loss_limit_pct": 0.02}, actor="me")
    assert b.cancel_pending("daily_loss_limit_pct", actor="me") is True
    assert b.cancel_pending("daily_loss_limit_pct", actor="me") is False
    assert audit.rows[-1][1] == "limits.loosen_cancelled"
    with pytest.raises(ControlsError):
        b.cancel_pending("nope", actor="me")


@pytest.mark.parametrize("changes", [
    {"max_order_value": 10_001},               # above the .env ceiling
    {"max_order_value": 0},
    {"max_order_value": -5},
    {"max_order_value": float("nan")},
    {"max_order_value": float("inf")},
    {"max_orders_per_day": 2.5},
    {"daily_loss_limit_pct": 1.5},
    {"price_band_pct": 0.01},                   # not adjustable from the phone
    {"allowed_symbols": 1},
    {"max_order_value": True},
])
def test_refuses_bad_changes(changes) -> None:  # type: ignore[no-untyped-def]
    b = make()
    with pytest.raises(ControlsError):
        b.request(changes, actor="me")
    assert b.effective() == CEIL


def test_validation_is_all_or_nothing() -> None:
    b = make()
    with pytest.raises(ControlsError):
        b.request({"max_order_value": 1_000, "max_position_value": 99_999}, actor="me")
    assert b.effective().max_order_value == 10_000


def test_back_to_the_ceiling_clears_the_override(db) -> None:  # type: ignore[no-untyped-def]
    _, store = db
    clock = Clock()
    b = make(store=store, clock=clock)
    b.request({"max_order_value": 1_000}, actor="me")
    b.request({"max_order_value": 10_000}, actor="me")
    clock.now += timedelta(hours=1)
    b.tick()
    assert store.load() == {}


def test_survives_restart_and_promotes_overdue_changes(db) -> None:  # type: ignore[no-untyped-def]
    _, store = db
    clock = Clock()
    b = make(store=store, clock=clock)
    b.request({"max_order_value": 1_000, "max_orders_per_day": 5}, actor="me")
    b.request({"max_orders_per_day": 20}, actor="me")
    clock.now += timedelta(hours=3)                            # server was down meanwhile
    seen: list[TradingLimits] = []
    b2 = make(store=store, clock=clock, seen=seen)
    assert b2.effective().max_order_value == 1_000
    assert b2.effective().max_orders_per_day == 20
    assert seen and seen[-1].max_order_value == 1_000         # engine gets limits at startup


def test_lowered_ceiling_wins_over_old_overrides(db) -> None:  # type: ignore[no-untyped-def]
    _, store = db
    clock = Clock()
    b = make(store=store, clock=clock)
    b.request({"max_order_value": 5_000}, actor="me")
    b.request({"max_order_value": 9_000}, actor="me")
    lower = TradingLimits(max_order_value=4_000, max_position_value=20_000)
    b2 = BoundedLimits(lower, store=store, clock=clock)
    assert b2.effective().max_order_value == 4_000
    clock.now += timedelta(hours=2)
    b2.tick()
    assert b2.effective().max_order_value == 4_000


def test_delay_has_a_floor() -> None:
    assert loosen_delay_from_env({}) == timedelta(hours=1)
    assert loosen_delay_from_env({"TRADING_CONTROLS_LOOSEN_DELAY_MINUTES": "1"}) == MIN_DELAY
    assert loosen_delay_from_env({"TRADING_CONTROLS_LOOSEN_DELAY_MINUTES": "120"}) == timedelta(hours=2)
    with pytest.raises(ControlsError):
        loosen_delay_from_env({"TRADING_CONTROLS_LOOSEN_DELAY_MINUTES": "soon"})
    with pytest.raises(ControlsError):
        BoundedLimits(CEIL, loosen_delay=timedelta(minutes=1))


def test_apply_to_engine_updates_gate_and_breaker() -> None:
    class Engine:
        gate = PreTradeGate(CEIL)
        breaker = CircuitBreaker(CEIL)

    eng = Engine()
    b = BoundedLimits(CEIL, on_change=apply_to_engine(eng), clock=Clock())
    b.request({"max_order_value": 500, "max_drawdown_pct": 0.05}, actor="me")
    assert eng.gate.limits.max_order_value == 500
    assert eng.breaker.limits.max_drawdown_pct == 0.05


# ── HTTP ─────────────────────────────────────────────────────

@pytest.fixture
def api(db):  # type: ignore[no-untyped-def]
    engine, store = db
    registry = DeviceRegistry(engine)
    authz = Authorizer(registry, read_token="legacy-read-token-0123456789")
    audit = Audit()
    clock = Clock()
    bounded = BoundedLimits(CEIL, store=store, audit=audit, clock=clock)
    app = FastAPI()
    app.include_router(controls_router(bounded, authz))
    _, reader = registry.redeem(registry.create_pairing_code("Tablet", "read").code)
    dev, controller = registry.redeem(registry.create_pairing_code("Pixel", "read,control").code)
    client = TestClient(app, client=("127.0.0.1", 5000))
    return client, reader, controller, dev.device_id, audit, clock


def test_http_read_tighten_loosen_cancel(api) -> None:  # type: ignore[no-untyped-def]
    client, reader, controller, device_id, audit, clock = api
    rh, ch = {"Authorization": f"Bearer {reader}"}, {"Authorization": f"Bearer {controller}"}
    r = client.get("/api/v1/controls/limits", headers=rh)
    assert r.status_code == 200 and r.json()["loosen_delay_minutes"] == 60
    order = next(x for x in r.json()["limits"] if x["field"] == "max_order_value")
    assert order == {"field": "max_order_value", "label": "Largest single order", "unit": "money",
                     "description": order["description"], "ceiling": 10_000.0, "value": 10_000.0, "pending": None}

    r = client.post("/api/v1/controls/limits", json={"changes": {"max_order_value": 3000}}, headers=ch)
    assert r.status_code == 200 and r.json()["changes"][0]["state"] == "applied"
    assert audit.rows[-1][0] == f"device:{device_id} (Pixel)"

    r = client.post("/api/v1/controls/limits", json={"changes": {"max_order_value": 6000}}, headers=ch)
    change = r.json()["changes"][0]
    assert change["state"] == "pending" and change["effective_at"].startswith("2026-12-21T10:00")
    lim = next(x for x in r.json()["limits"] if x["field"] == "max_order_value")
    assert lim["value"] == 3000 and lim["pending"]["value"] == 6000

    assert client.delete("/api/v1/controls/limits/pending/max_order_value", headers=ch).status_code == 204
    assert client.delete("/api/v1/controls/limits/pending/max_order_value", headers=ch).status_code == 404
    assert client.delete("/api/v1/controls/limits/pending/bogus", headers=ch).status_code == 404


def test_http_scopes_and_validation(api) -> None:  # type: ignore[no-untyped-def]
    client, reader, controller, _, _, _ = api
    rh, ch = {"Authorization": f"Bearer {reader}"}, {"Authorization": f"Bearer {controller}"}
    assert client.get("/api/v1/controls/limits").status_code == 401
    assert client.post("/api/v1/controls/limits", json={"changes": {"max_order_value": 1}}, headers=rh).status_code == 403
    assert client.post("/api/v1/controls/limits", json={"changes": {"max_order_value": 99_999}}, headers=ch).status_code == 422
    assert client.post("/api/v1/controls/limits", json={"changes": {}}, headers=ch).status_code == 422
    assert client.post("/api/v1/controls/limits", json={"changes": {"x": 1}}, headers=ch).status_code == 422
