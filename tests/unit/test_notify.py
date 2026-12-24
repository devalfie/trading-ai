"""
tests/unit/test_notify.py
=========================
Phone alerts: activity → alert mapping, throttling, ntfy payloads, failure
isolation and engine/funding wiring.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from trading_ai.brokers.paper import PaperBroker
from trading_ai.core.models import TimeFrame
from trading_ai.engine.activity import ActivityLog
from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig
from trading_ai.notify import (
    Alert,
    AlertThrottle,
    BackgroundNotifier,
    MemoryNotifier,
    NotifyConfigError,
    NotifyingSubscriber,
    NtfyNotifier,
    attach_funding_notifier,
    attach_notifier,
)

TOPIC = "t" * 24


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def engine() -> DecisionEngine:
    b = PaperBroker(initial_capital=100_000.0)
    b.connect()
    return DecisionEngine(broker=b, signal_generators={},
                          config=EngineConfig(primary_timeframe=TimeFrame.D1),
                          initial_capital=100_000.0)


def _alert_for(kind: str, message: str = "m", level: str = "info", **data: Any) -> Alert | None:
    log = ActivityLog()
    item = log.record(kind, message, level=level, symbol=data.pop("symbol", None),  # type: ignore[arg-type]
                      **data)
    return NotifyingSubscriber(MemoryNotifier()).to_alert(item)


# ── mapping ──────────────────────────────────────────────────

def test_fill_alerts() -> None:
    a = _alert_for("order", "BUY 10 AAPL @ 190.00 — filled", symbol="AAPL",
                   side="buy", status="filled")
    assert a is not None and a.title == "Bought AAPL" and a.priority == "default"
    assert _alert_for("order", side="sell", status="filled", symbol="X").title == "Sold X"  # type: ignore[union-attr]
    assert _alert_for("order", side="buy", status="submitted", symbol="X") is None
    assert _alert_for("order", side="buy", status="rejected", symbol="X").priority == "high"  # type: ignore[union-attr]


def test_signals_ignored_and_critical_promoted() -> None:
    assert _alert_for("signal", "BUY signal") is None
    assert _alert_for("error", level="critical").priority == "high"  # type: ignore[union-attr]


def test_breaker_kill_and_reconciliation_are_urgent() -> None:
    assert _alert_for("breaker", level="critical").priority == "urgent"  # type: ignore[union-attr]
    assert _alert_for("breaker", level="warning").priority == "high"  # type: ignore[union-attr]
    assert _alert_for("kill").priority == "urgent"  # type: ignore[union-attr]
    a = _alert_for("pause", "Trading paused: reconciliation mismatch (2 checks)")
    assert a is not None and a.priority == "urgent" and "Reconciliation" in a.title


def test_pause_from_kill_or_breaker_not_duplicated() -> None:
    assert _alert_for("pause", "Trading paused: KILL: phone") is None
    assert _alert_for("pause", "Trading paused: circuit breaker: daily loss") is None
    assert _alert_for("pause", "Trading paused: manual").title == "Trading paused"  # type: ignore[union-attr]


def test_subscriber_never_raises() -> None:
    class Boom:
        def send(self, alert: Alert) -> bool:
            raise RuntimeError("down")

    item = ActivityLog().record("kill", "x")
    NotifyingSubscriber(Boom()).on_activity(item)  # must not raise


# ── engine wiring ────────────────────────────────────────────

def test_attach_notifier_sees_engine_actions(engine: DecisionEngine) -> None:
    mem = MemoryNotifier()
    detach = attach_notifier(engine, mem, background=False)
    engine.pause("going on holiday")
    engine.resume()
    engine.kill("phone")
    titles = [a.title for a in mem.alerts]
    assert titles[0] == "[paper] Trading paused"
    assert "[paper] Trading resumed" in titles
    assert any("KILL SWITCH" in t for t in titles)
    assert sum("paused" in t for t in titles) == 1  # kill's own pause not repeated
    # activity feed still works as before
    assert engine.activity.recent(1)[0].kind == "kill"
    detach()
    n = len(mem.alerts)
    engine.resume()
    assert len(mem.alerts) == n


def test_attach_notifier_background_delivery(engine: DecisionEngine) -> None:
    mem = MemoryNotifier()
    bg = BackgroundNotifier(mem)
    attach_notifier(engine, bg)
    engine.pause("x")
    assert bg.flush(2.0)
    assert [a.title for a in mem.alerts] == ["[paper] Trading paused"]
    bg.close()


def test_background_drops_when_full() -> None:
    class Slow:
        def __init__(self) -> None:
            import threading
            self.gate = threading.Event()

        def send(self, alert: Alert) -> bool:
            self.gate.wait(2)
            return True

    slow = Slow()
    bg = BackgroundNotifier(slow, maxsize=1)
    results = [bg.send(Alert("t", str(i))) for i in range(5)]
    assert results.count(False) >= 3 and bg.dropped >= 3
    slow.gate.set()
    bg.close()


def test_funding_notifier_wraps_methods() -> None:
    class Service:
        def request(self, direction: str, amount: Any, bank: str, key: str,
                    actor: str) -> tuple[Any, str]:
            t = SimpleNamespace(transfer_id="abcdef123456", direction=SimpleNamespace(
                value="withdrawal"), amount_cents=50_000, currency="USD", requested_via="phone")
            return t, "challenge"

    svc = Service()
    mem = MemoryNotifier()
    detach = attach_funding_notifier(svc, mem)
    out = svc.request("withdrawal", "500", "b1", "k", "phone")
    assert out[1] == "challenge"
    a = mem.alerts[0]
    assert a.title == "Withdrawal requested" and "500.00 USD" in a.message
    assert "challenge" not in a.message  # never leak the confirmation code
    detach()
    svc.request("withdrawal", "500", "b1", "k", "phone")
    assert len(mem.alerts) == 1


# ── throttle ─────────────────────────────────────────────────

def test_throttle_dedupes_and_limits_but_urgent_passes() -> None:
    clock = FakeClock()
    th = AlertThrottle(per_minute=60, burst=2, dedupe_seconds=30, clock=clock)
    assert th.allow(Alert("a", "1"))
    assert not th.allow(Alert("a", "1"))          # duplicate
    assert th.allow(Alert("b", "2"))
    assert not th.allow(Alert("c", "3"))          # bucket empty
    assert th.allow(Alert("k", "kill", priority="urgent"))
    clock.t += 31
    assert th.allow(Alert("a", "1"))


# ── ntfy ─────────────────────────────────────────────────────

def _ntfy(handler: Any, **kw: Any) -> NtfyNotifier:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return NtfyNotifier(topic=TOPIC, client=client, **kw)


def test_ntfy_posts_json_to_root() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"id": "1"})

    n = _ntfy(handler, token="tk_secret", url="https://push.example.com/")
    assert n.send(Alert("Bought AAPL", "BUY 10 AAPL", priority="high", tags=("x",)))
    req = seen[0]
    assert str(req.url) == "https://push.example.com/"
    assert req.headers["authorization"] == "Bearer tk_secret"
    body = json.loads(req.content)
    assert body == {"topic": TOPIC, "title": "Bought AAPL", "message": "BUY 10 AAPL",
                    "priority": 4, "tags": ["x"]}


def test_ntfy_failures_never_raise() -> None:
    def boom(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    n = _ntfy(boom)
    assert n.send(Alert("t", "m")) is False and n.failed == 1
    n2 = _ntfy(lambda r: httpx.Response(403))
    assert n2.send(Alert("t", "m")) is False


def test_ntfy_config_guards() -> None:
    with pytest.raises(NotifyConfigError):
        NtfyNotifier(topic="trades")                     # guessable public topic
    NtfyNotifier(topic="trades", token="tk_x")            # fine with a token
    with pytest.raises(NotifyConfigError):
        NtfyNotifier(topic=TOPIC, url="http://push.example.com")  # plaintext
    NtfyNotifier(topic="t", url="http://localhost:8080")
    with pytest.raises(NotifyConfigError):
        NtfyNotifier(topic="a/b", token="x")


def test_ntfy_from_env() -> None:
    env = {"TRADING_NOTIFY_NTFY_TOPIC": TOPIC, "TRADING_NOTIFY_NTFY_URL": "https://n.example"}
    n = NtfyNotifier.from_env(env.get)
    assert n is not None and n.url == "https://n.example/"
    assert NtfyNotifier.from_env({}.get) is None


def test_an_important_alert_raised_offline_arrives_when_back() -> None:
    class Phone:
        def __init__(self) -> None:
            self.online = False
            self.failed = 0
            self.got: list[Alert] = []

        def send(self, alert: Alert) -> bool:
            if not self.online:
                self.failed += 1
                return False
            self.got.append(alert)
            return True

    phone = Phone()
    bg = BackgroundNotifier(phone, retry_every=0.05)
    bg.send(Alert(title="Stop-loss not being checked", message="m", priority="urgent"))
    bg.send(Alert(title="Bought AAPL", message="m"))          # routine: not kept
    assert bg.flush() and not phone.got
    phone.online = True
    deadline = time.monotonic() + 5
    while not phone.got and time.monotonic() < deadline:
        time.sleep(0.02)
    bg.close()
    assert [a.title for a in phone.got] == ["Stop-loss not being checked"]
    assert "sent late" in phone.got[0].message
