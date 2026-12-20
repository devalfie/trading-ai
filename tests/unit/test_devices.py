"""Per-device tokens and QR pairing (phase 2, W1)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from click.testing import CliRunner
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select

from trading_ai.api.config import ApiSettings
from trading_ai.api.devices import (
    DEFAULT_PINS,
    Authorizer,
    DeviceError,
    DeviceRegistry,
    PairingLimiter,
    devices_router,
    normalize_code,
    pairing_uri,
    parse_scopes,
    pins_from_env,
    warn_legacy_tokens,
)
from trading_ai.notify.base import MemoryNotifier
from trading_ai.storage.audit import AuditLog
from trading_ai.storage.devices_schema import devices, pairing_codes

READ = "r" * 40
CONTROL = "c" * 40
FUNDING = "f" * 40
T0 = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: float) -> None:
        self.now += timedelta(**kw)


class Tick:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def db(tmp_path):  # type: ignore[no-untyped-def]
    return create_engine(f"sqlite:///{tmp_path / 'devices.db'}")


@pytest.fixture
def registry(db, clock: Clock) -> DeviceRegistry:  # type: ignore[no-untyped-def]
    return DeviceRegistry(db, clock=clock)


def _app(registry: DeviceRegistry, *, legacy: bool = True, notifier=None, audit=None,
         limiter: PairingLimiter | None = None) -> tuple[TestClient, Authorizer]:
    authz = Authorizer(registry, read_token=READ if legacy else None,
                       control_token=CONTROL if legacy else None,
                       funding_token=FUNDING if legacy else None)
    app = FastAPI()
    app.include_router(devices_router(registry, authz, notifier=notifier, audit=audit,
                                      limiter=limiter))

    @app.get("/api/v1/account", dependencies=[Depends(authz.require_scope("read"))])
    def account() -> dict[str, str]:
        return {"ok": "yes"}

    @app.post("/api/v1/control/pause")
    def pause(who=Depends(authz.require_scope("control"))) -> dict[str, str]:  # type: ignore[no-untyped-def]
        return {"by": who.label}

    @app.post("/api/v1/funding/transfers",
              dependencies=[Depends(authz.require_scope("funding"))])
    def transfer() -> dict[str, str]:
        return {"ok": "yes"}

    return TestClient(app, client=("127.0.0.1", 50000)), authz


def _h(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _pair(client: TestClient, registry: DeviceRegistry, scopes: str = "read",
          name: str = "Pixel") -> dict:
    code = registry.create_pairing_code(name, scopes).code
    r = client.post("/api/v1/pair", json={"code": code})
    assert r.status_code == 201, r.text
    return r.json()


# ── codes ────────────────────────────────────────────────────

def test_code_works_once(registry: DeviceRegistry) -> None:
    client, _ = _app(registry)
    code = registry.create_pairing_code("Pixel", "read").code
    first = client.post("/api/v1/pair", json={"code": code})
    assert first.status_code == 201
    assert first.json()["token"].startswith("tai_")
    second = client.post("/api/v1/pair", json={"code": code})
    assert second.status_code == 401


def test_code_expires_after_five_minutes(registry: DeviceRegistry, clock: Clock) -> None:
    client, _ = _app(registry)
    code = registry.create_pairing_code("Pixel", "read").code
    clock.advance(minutes=5, seconds=1)
    assert client.post("/api/v1/pair", json={"code": code}).status_code == 401


def test_code_just_inside_window_works(registry: DeviceRegistry, clock: Clock) -> None:
    client, _ = _app(registry)
    code = registry.create_pairing_code("Pixel", "read").code
    clock.advance(minutes=4, seconds=59)
    assert client.post("/api/v1/pair", json={"code": code}).status_code == 201


def test_manual_entry_is_forgiving(registry: DeviceRegistry) -> None:
    client, _ = _app(registry)
    code = registry.create_pairing_code("Pixel", "read").code
    typed = " " + code.lower().replace("-", " ").replace("0", "o").replace("1", "l") + " "
    assert client.post("/api/v1/pair", json={"code": typed}).status_code == 201


def test_ttl_longer_than_five_minutes_refused(registry: DeviceRegistry) -> None:
    with pytest.raises(DeviceError):
        registry.create_pairing_code("Pixel", "read", ttl=timedelta(minutes=10))


def test_code_alphabet_has_no_lookalikes() -> None:
    for _ in range(50):
        from trading_ai.api.devices import generate_code

        raw = normalize_code(generate_code())
        assert len(raw) == 10 and not set(raw) & set("ILOU")


def test_wrong_codes_hit_the_limiter(registry: DeviceRegistry) -> None:
    tick = Tick()
    client, _ = _app(registry, limiter=PairingLimiter(max_failures=3, window=60, clock=tick))
    for _ in range(3):
        assert client.post("/api/v1/pair", json={"code": "AAAAA-AAAAA"}).status_code == 401
    good = registry.create_pairing_code("Pixel", "read").code
    r = client.post("/api/v1/pair", json={"code": good})
    assert r.status_code == 429 and int(r.headers["Retry-After"]) >= 1
    tick.t = 61
    assert client.post("/api/v1/pair", json={"code": good}).status_code == 201


# ── tokens and scopes ────────────────────────────────────────

def test_device_token_reads(registry: DeviceRegistry) -> None:
    client, _ = _app(registry)
    token = _pair(client, registry)["token"]
    assert client.get("/api/v1/account", headers=_h(token)).status_code == 200


def test_read_device_cannot_control_or_move_money(registry: DeviceRegistry) -> None:
    client, _ = _app(registry)
    token = _pair(client, registry, "read")["token"]
    assert client.post("/api/v1/control/pause", headers=_h(token)).status_code == 403
    assert client.post("/api/v1/funding/transfers", headers=_h(token)).status_code == 403


def test_control_device_can_pause_but_not_fund(registry: DeviceRegistry) -> None:
    client, _ = _app(registry)
    out = _pair(client, registry, "control", name="Pixel 9")
    assert out["scopes"] == ["read", "control"]
    r = client.post("/api/v1/control/pause", headers=_h(out["token"]))
    assert r.status_code == 200 and r.json() == {"by": "Pixel 9"}
    assert client.post("/api/v1/funding/transfers", headers=_h(out["token"])).status_code == 403


def test_revoked_token_gets_401_without_restart(registry: DeviceRegistry) -> None:
    client, _ = _app(registry)
    out = _pair(client, registry)
    assert client.get("/api/v1/account", headers=_h(out["token"])).status_code == 200
    assert registry.revoke(out["device_id"])  # e.g. from the CLI, another process
    assert client.get("/api/v1/account", headers=_h(out["token"])).status_code == 401


def test_missing_and_unknown_tokens_401(registry: DeviceRegistry) -> None:
    client, _ = _app(registry)
    assert client.get("/api/v1/account").status_code == 401
    assert client.get("/api/v1/account", headers=_h("tai_" + "x" * 43)).status_code == 401
    assert client.get("/api/v1/account", headers=_h("nope")).status_code == 401


def test_unavailable_feature_is_403_before_auth(registry: DeviceRegistry) -> None:
    authz = Authorizer(registry, read_token=READ)
    app = FastAPI()

    @app.get("/x", dependencies=[Depends(authz.require_scope("funding", available=lambda: False))])
    def x() -> None:
        return None

    assert TestClient(app).get("/x").status_code == 403


# ── legacy tokens ────────────────────────────────────────────

def test_legacy_tokens_still_pass(registry: DeviceRegistry) -> None:
    client, _ = _app(registry)
    assert client.get("/api/v1/account", headers=_h(READ)).status_code == 200
    assert client.post("/api/v1/control/pause", headers=_h(READ)).status_code == 403
    assert client.post("/api/v1/control/pause", headers=_h(CONTROL)).status_code == 200
    assert client.post("/api/v1/funding/transfers", headers=_h(CONTROL)).status_code == 403
    assert client.post("/api/v1/funding/transfers", headers=_h(FUNDING)).status_code == 200


def test_legacy_warning_at_startup(caplog: pytest.LogCaptureFixture) -> None:
    from loguru import logger

    handler = logger.add(lambda m: logging.getLogger("t").warning(m), level="WARNING")
    try:
        with caplog.at_level(logging.WARNING):
            used = warn_legacy_tokens(ApiSettings(token=READ, control_token=CONTROL))
    finally:
        logger.remove(handler)
    assert used == ["TRADING_API_TOKEN", "TRADING_API_CONTROL_TOKEN"]
    assert "trading-ai pair" in caplog.text


def test_scope_enabled_tracks_devices(registry: DeviceRegistry) -> None:
    client, authz = _app(registry, legacy=False)
    assert not authz.scope_enabled("control")
    out = _pair(client, registry, "control")
    assert authz.scope_enabled("control")
    registry.revoke(out["device_id"])
    assert not authz.scope_enabled("control")


# ── nothing secret at rest ───────────────────────────────────

def test_no_plaintext_token_or_code_in_db_or_audit(registry: DeviceRegistry, db) -> None:  # type: ignore[no-untyped-def]
    audit = AuditLog(db)
    client, _ = _app(registry, audit=audit)
    code = registry.create_pairing_code("Pixel", "read").code
    token = client.post("/api/v1/pair", json={"code": code}).json()["token"]
    with db.connect() as conn:
        dumped = repr(conn.execute(select(devices)).all()) + repr(
            conn.execute(select(pairing_codes)).all())
    dumped += repr(audit.entries())
    assert token not in dumped and token[4:] not in dumped
    assert normalize_code(code) not in dumped and code not in dumped
    assert any(e["action"] == "device.pair" for e in audit.entries())


# ── device routes ────────────────────────────────────────────

def test_list_devices_marks_current(registry: DeviceRegistry) -> None:
    client, _ = _app(registry)
    a = _pair(client, registry, name="A")
    _pair(client, registry, name="B")
    rows = client.get("/api/v1/devices", headers=_h(a["token"])).json()
    assert [(r["name"], r["current"]) for r in rows] == [("A", True), ("B", False)]
    assert all("token" not in r and "token_sha256" not in r for r in rows)


def test_device_can_revoke_itself(registry: DeviceRegistry) -> None:
    client, _ = _app(registry)
    a = _pair(client, registry)
    assert client.delete(f"/api/v1/devices/{a['device_id']}",
                         headers=_h(a["token"])).status_code == 204
    assert client.get("/api/v1/account", headers=_h(a["token"])).status_code == 401


def test_read_device_cannot_revoke_another(registry: DeviceRegistry) -> None:
    client, _ = _app(registry)
    a = _pair(client, registry, name="A")
    b = _pair(client, registry, name="B")
    r = client.delete(f"/api/v1/devices/{b['device_id']}", headers=_h(a["token"]))
    assert r.status_code == 403


def test_control_credential_can_revoke_another(registry: DeviceRegistry) -> None:
    client, _ = _app(registry)
    a = _pair(client, registry, name="A")
    assert client.delete(f"/api/v1/devices/{a['device_id']}",
                         headers=_h(CONTROL)).status_code == 204
    assert client.delete(f"/api/v1/devices/{a['device_id']}",
                         headers=_h(CONTROL)).status_code == 404


def test_last_seen_is_throttled(registry: DeviceRegistry, clock: Clock) -> None:
    client, _ = _app(registry)
    a = _pair(client, registry)
    clock.advance(seconds=10)
    client.get("/api/v1/account", headers=_h(a["token"]))
    assert registry.get(a["device_id"]).last_seen_at == T0  # type: ignore[union-attr]
    clock.advance(seconds=60)
    client.get("/api/v1/account", headers=_h(a["token"]))
    assert registry.get(a["device_id"]).last_seen_at == clock.now  # type: ignore[union-attr]


def test_funding_pairing_sends_urgent_alert(registry: DeviceRegistry) -> None:
    notifier = MemoryNotifier()
    client, _ = _app(registry, notifier=notifier)
    out = _pair(client, registry, "funding")
    assert out["scopes"] == ["read", "funding"]
    [alert] = notifier.alerts
    assert alert.priority == "urgent" and out["device_id"] in alert.message
    assert out["token"] not in alert.message


# ── QR contents ──────────────────────────────────────────────

def test_pairing_uri_round_trips() -> None:
    uri = pairing_uri("https://box.tail1234.ts.net/", "ABCDE-12345")
    parts = urlsplit(uri)
    assert (parts.scheme, parts.netloc) == ("tradingai", "pair")
    q = parse_qs(parts.query)
    assert q["u"] == ["https://box.tail1234.ts.net"]
    assert q["c"] == ["ABCDE-12345"]
    assert q["p"][0].split(",") == list(DEFAULT_PINS)


@pytest.mark.parametrize("url", ["http://box.ts.net", "https://", "https://box.ts.net/?x=1",
                                 "https://user:pw@box.ts.net"])
def test_pairing_uri_rejects_bad_urls(url: str) -> None:
    with pytest.raises(DeviceError):
        pairing_uri(url, "ABCDE-12345")


def test_pins_from_env() -> None:
    assert pins_from_env(lambda _: None) == DEFAULT_PINS
    two = f"{DEFAULT_PINS[0]},{DEFAULT_PINS[1]}"
    assert pins_from_env(lambda _: two) == DEFAULT_PINS
    with pytest.raises(DeviceError):
        pins_from_env(lambda _: DEFAULT_PINS[0])          # no backup pin
    with pytest.raises(DeviceError):
        pins_from_env(lambda _: "abc,def")


def test_scopes_parse() -> None:
    assert parse_scopes("control") == {"read", "control"}
    with pytest.raises(DeviceError):
        parse_scopes("read,admin")


# ── CLI ──────────────────────────────────────────────────────

def test_cli_pair_list_revoke(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from trading_ai.cli.pairing import devices as devices_cmd
    from trading_ai.cli.pairing import pair

    url = f"sqlite:///{tmp_path / 'cli.db'}"
    runner = CliRunner()
    r = runner.invoke(pair, ["--name", "Pixel", "--url", "https://box.tail1.ts.net", "--db", url])
    assert r.exit_code == 0, r.output
    assert "Code" in r.output

    reg = DeviceRegistry(create_engine(url))
    with reg.engine.connect() as conn:
        assert conn.execute(select(pairing_codes)).first() is not None
    assert runner.invoke(devices_cmd, ["list", "--db", url]).exit_code == 0


def test_cli_funding_needs_typed_confirmation(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from trading_ai.cli.pairing import pair

    url = f"sqlite:///{tmp_path / 'cli.db'}"
    args = ["--name", "P", "--scopes", "funding", "--url", "https://b.ts.net", "--db", url]
    r = CliRunner().invoke(pair, args, input="yes\n")
    assert r.exit_code == 1
    reg = DeviceRegistry(create_engine(url))
    with reg.engine.connect() as conn:
        assert conn.execute(select(pairing_codes)).first() is None
    assert CliRunner().invoke(pair, args, input="FUNDING\n").exit_code == 0


def test_cli_refuses_http_url(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from trading_ai.cli.pairing import pair

    r = CliRunner().invoke(pair, ["--name", "P", "--url", "http://b.ts.net",
                                  "--db", f"sqlite:///{tmp_path / 'x.db'}"])
    assert r.exit_code == 2
