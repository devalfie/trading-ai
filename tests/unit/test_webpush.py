"""Web push (phase 2 W2): encryption, fan-out, endpoint hygiene and the HTTP routes."""

from __future__ import annotations

import base64
import json
from typing import Any

import http_ece
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pywebpush import WebPusher
from sqlalchemy import create_engine

from trading_ai.api.devices import Authorizer, DeviceRegistry
from trading_ai.notify.base import Alert, MemoryNotifier
from trading_ai.notify.webpush import (
    CombinedNotifier,
    PushConfigError,
    PushStore,
    Subscription,
    WebPushNotifier,
    combine,
    generate_vapid_private_key,
    level_of,
    payload_for,
    push_router,
    validate_endpoint,
    validate_keys,
    vapid_public_key,
)


def _b(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _phone_keys() -> tuple[ec.EllipticCurvePrivateKey, str, str, bytes]:
    priv = ec.generate_private_key(ec.SECP256R1())
    pub = priv.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    auth = b"0123456789abcdef"
    return priv, _e(pub), _e(auth), auth


class FakeSender:
    def __init__(self, codes: dict[str, int] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.codes = codes or {}

    def __call__(self, info: dict[str, Any], payload: str) -> int:
        self.calls.append((info["endpoint"], json.loads(payload)))
        return self.codes.get(info["endpoint"], 201)


@pytest.fixture
def engine(tmp_path):  # type: ignore[no-untyped-def]
    return create_engine(f"sqlite:///{tmp_path / 'push.db'}")


@pytest.fixture
def store(engine) -> PushStore:  # type: ignore[no-untyped-def]
    s = PushStore(engine)
    s.create_tables()
    return s


def _sub(device: str, level: str = "info") -> Subscription:
    _, p256dh, auth, _ = _phone_keys()
    return Subscription(device, f"https://ntfy.example/up{device}?up=1", p256dh, auth, level)


# ── encryption ───────────────────────────────────────────────

def test_rfc8291_reference_vector_decrypts() -> None:
    """RFC 8291 Appendix A: the library we encrypt with interoperates with the standard."""
    receiver = ec.derive_private_key(int.from_bytes(_b("q1dXpw3UpT5VOmu_cf_v6ih07Aems3njxI-JWgLcM94"), "big"),
                                     ec.SECP256R1())
    body = _b("DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzA"
              "C8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")
    plain = http_ece.decrypt(body, private_key=receiver, auth_secret=_b("BTBZMqHH6r4Tts7J_aSIgg"), version="aes128gcm")
    assert plain == b"When I grow up, I want to be a watermelon"


def test_our_payload_decrypts_on_the_phone() -> None:
    priv, p256dh, auth_b64, auth = _phone_keys()
    payload = payload_for(Alert("Circuit breaker tripped", "Daily loss 3.1%", priority="urgent", kind="breaker"), "critical")
    sub = Subscription("d1", "https://push.example/x", p256dh, auth_b64)
    encoded = WebPusher(sub.info()).encode(payload.encode(), content_encoding="aes128gcm")
    plain = http_ece.decrypt(encoded["body"], private_key=priv, auth_secret=auth, version="aes128gcm")
    assert json.loads(plain) == {"title": "Circuit breaker tripped", "message": "Daily loss 3.1%",
                                 "level": "critical", "kind": "breaker"}


# ── fan-out ──────────────────────────────────────────────────

def test_breaker_trip_sends_exactly_one_push_per_device(store: PushStore) -> None:
    for d in ("a", "b", "c"):
        store.upsert(_sub(d))
    sender = FakeSender()
    notifier = WebPushNotifier(store, sender)
    assert notifier.send(Alert("Circuit breaker tripped", "halted", priority="urgent", kind="breaker"))
    assert sorted(e for e, _ in sender.calls) == sorted(s.endpoint for s in store.list())
    assert len(sender.calls) == 3


def test_min_level_filter(store: PushStore) -> None:
    store.upsert(_sub("all", "info"))
    store.upsert(_sub("urgent-only", "critical"))
    sender = FakeSender()
    n = WebPushNotifier(store, sender)
    n.send(Alert("Filled", "BUY 5 AAPL", priority="default", kind="fill"))
    assert [e for e, _ in sender.calls] == ["https://ntfy.example/upall?up=1"]
    sender.calls.clear()
    n.send(Alert("KILL", "closing all", priority="urgent", kind="kill"))
    assert len(sender.calls) == 2


def test_gone_endpoint_is_removed_but_server_errors_are_kept(store: PushStore) -> None:
    gone, flaky = _sub("gone"), _sub("flaky")
    store.upsert(gone)
    store.upsert(flaky)
    n = WebPushNotifier(store, FakeSender({gone.endpoint: 410, flaky.endpoint: 500}))
    assert n.send(Alert("x", "y", priority="urgent")) is False
    assert [s.device_id for s in store.list()] == ["flaky"]


def test_revoked_device_gets_nothing_and_is_forgotten(store: PushStore) -> None:
    store.upsert(_sub("alive"))
    store.upsert(_sub("revoked"))
    sender = FakeSender()
    n = WebPushNotifier(store, sender, is_active=lambda d: d == "alive")
    n.send(Alert("x", "y", priority="urgent"))
    assert len(sender.calls) == 1
    assert [s.device_id for s in store.list()] == ["alive"]


def test_send_never_raises(store: PushStore) -> None:
    store.upsert(_sub("a"))

    def boom(info: dict[str, Any], payload: str) -> int:
        raise ConnectionError("network down")

    assert WebPushNotifier(store, boom).send(Alert("x", "y", priority="urgent")) is False


def test_duplicate_alerts_are_throttled(store: PushStore) -> None:
    store.upsert(_sub("a"))
    sender = FakeSender()
    n = WebPushNotifier(store, sender)
    n.send(Alert("Filled", "same"))
    n.send(Alert("Filled", "same"))
    assert len(sender.calls) == 1


def test_levels_and_payload() -> None:
    assert level_of(Alert("a", "b", priority="urgent")) == "critical"
    assert level_of(Alert("a", "b", priority="high")) == "warning"
    assert level_of(Alert("a", "b", priority="low")) == "info"
    p = json.loads(payload_for(Alert("t", "m" * 5000, data={"transfer_id": "tr_1", "secret": "x"}), "info"))
    assert len(p["message"]) == 1000 and p["transfer_id"] == "tr_1" and "secret" not in p


def test_combine() -> None:
    a, b = MemoryNotifier(), MemoryNotifier()
    assert combine(None, None) is None
    assert combine(a, None) is a
    both = combine(a, b)
    assert isinstance(both, CombinedNotifier) and both.send(Alert("x", "y"))
    assert len(a.alerts) == len(b.alerts) == 1


# ── validation ───────────────────────────────────────────────

@pytest.mark.parametrize("url", [
    "http://ntfy.sh/up1", "https://127.0.0.1/x", "https://10.0.0.5/x", "https://[::1]/x",
    "https://169.254.169.254/latest", "https://localhost/x", "https://user:pw@ntfy.sh/x", "ftp://x/y",
    "https://ntfy.sh/" + "a" * 3000,
])
def test_endpoint_rejected(url: str) -> None:
    with pytest.raises(PushConfigError):
        validate_endpoint(url)


@pytest.mark.parametrize("url", ["https://ntfy.sh/upAbC?up=1", "https://ntfy.box.tail1234.ts.net/up1", "https://8.8.8.8/x"])
def test_endpoint_accepted(url: str) -> None:
    assert validate_endpoint(url) == url


def test_key_validation() -> None:
    _, p256dh, auth, _ = _phone_keys()
    validate_keys(p256dh, auth)
    with pytest.raises(PushConfigError):
        validate_keys(p256dh[:-4], auth)
    with pytest.raises(PushConfigError):
        validate_keys(p256dh, _e(b"short"))


def test_vapid_keys() -> None:
    pem = generate_vapid_private_key()
    pub = vapid_public_key(pem)
    assert pub is not None and len(_b(pub)) == 65
    assert vapid_public_key("not a key") is None


def test_from_env() -> None:
    store = PushStore(create_engine("sqlite://"))
    assert WebPushNotifier.from_env(store, env={"TRADING_PUSH_DISABLED": "1"}.get) is None
    n = WebPushNotifier.from_env(store, env={"TRADING_PUSH_VAPID_PRIVATE_KEY": generate_vapid_private_key()}.get)
    assert n is not None and n.vapid_public_key is not None


# ── HTTP routes ──────────────────────────────────────────────

@pytest.fixture
def api(engine, store):  # type: ignore[no-untyped-def]
    registry = DeviceRegistry(engine)
    authz = Authorizer(registry, read_token="legacy-read-token-0123456789")
    sender = FakeSender()
    notifier = WebPushNotifier(store, sender, vapid_public_key="PUBKEY")
    app = FastAPI()
    app.include_router(push_router(store, authz, sender=notifier))
    device, token = registry.redeem(registry.create_pairing_code("Pixel", "read").code)
    return TestClient(app, client=("127.0.0.1", 5000)), token, device.device_id, sender


def _body(level: str = "warning") -> dict[str, str]:
    _, p256dh, auth, _ = _phone_keys()
    return {"endpoint": "https://ntfy.sh/upXyZ?up=1", "p256dh": p256dh, "auth": auth, "min_level": level}


def test_register_test_and_unregister(api, store: PushStore) -> None:  # type: ignore[no-untyped-def]
    client, token, device_id, sender = api
    h = {"Authorization": f"Bearer {token}"}
    r = client.put("/api/v1/devices/me/push", json=_body(), headers=h)
    assert r.status_code == 200, r.text
    assert r.json() == {"device_id": device_id, "min_level": "warning", "vapid_public_key": "PUBKEY"}
    assert store.get(device_id) is not None
    # re-registering replaces, never duplicates
    assert client.put("/api/v1/devices/me/push", json=_body("critical"), headers=h).status_code == 200
    assert [s.min_level for s in store.list()] == ["critical"]
    t = client.post("/api/v1/devices/me/push/test", headers=h)
    assert t.status_code == 202 and t.json() == {"delivered": True}
    assert sender.calls[-1][1]["kind"] == "test"
    assert client.delete("/api/v1/devices/me/push", headers=h).status_code == 204
    assert store.list() == []
    assert client.post("/api/v1/devices/me/push/test", headers=h).status_code == 404


def test_routes_refuse_bad_callers_and_input(api) -> None:  # type: ignore[no-untyped-def]
    client, token, _, _ = api
    assert client.put("/api/v1/devices/me/push", json=_body()).status_code == 401
    legacy = {"Authorization": "Bearer legacy-read-token-0123456789"}
    assert client.put("/api/v1/devices/me/push", json=_body(), headers=legacy).status_code == 400
    bad = _body() | {"endpoint": "https://192.168.1.10/up"}
    h = {"Authorization": f"Bearer {token}"}
    assert client.put("/api/v1/devices/me/push", json=bad, headers=h).status_code == 422
    assert client.put("/api/v1/devices/me/push", json=_body() | {"min_level": "loud"}, headers=h).status_code == 422
