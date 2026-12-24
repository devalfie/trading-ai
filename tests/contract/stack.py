"""
tests.contract.stack
====================
A fully wired, seeded phone API (paper broker, database history, simulated
funding, all three tokens) for the contract tests and for
``scripts/export_openapi.py``.

Every list the phone reads gets at least one real item, so snapshots exercise
every field the app parses, not just empty arrays.
"""

from __future__ import annotations

import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from trading_ai.api.app import create_app
from trading_ai.api.config import ApiSettings
from trading_ai.api.devices import DeviceRegistry
from trading_ai.api.history import HistorySource
from trading_ai.brokers.paper import PaperBroker
from trading_ai.core.events import EventBus, OrderEvent
from trading_ai.core.models import Order, OrderSide, TimeFrame
from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig
from trading_ai.funding import FundingLimits, FundingService, FundingStore, SimulatedProvider
from trading_ai.risk.limits import TradingLimits
from trading_ai.storage import TradeRecorder, TradingStore
from trading_ai.storage.explanations import ExplanationStore

REPO = Path(__file__).resolve().parents[2]
MOBILE_DOC = REPO / "docs" / "mobile-api.md"
OPENAPI_FILE = REPO / "docs" / "openapi.json"
SNAPSHOT_DIR = REPO / "android" / "app" / "src" / "test" / "resources" / "contract"

# Fake tokens for an in-process test server; never valid anywhere else.
READ, CONTROL, FUNDING = "r" * 40, "c" * 40, "f" * 40
BOOK = "paper:contract"


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@dataclass
class Stack:
    app: FastAPI
    client: TestClient
    engine: DecisionEngine
    broker: PaperBroker
    funding: FundingService
    bank_account_id: str
    devices: DeviceRegistry


def _seed_trading(store: TradingStore) -> tuple[DecisionEngine, PaperBroker]:
    broker = PaperBroker(initial_capital=100_000.0)
    broker.connect()
    broker.set_price("AAPL", 100.0)
    broker.set_price("MSFT", 400.0)
    engine = DecisionEngine(
        broker=broker, signal_generators={},
        config=EngineConfig(primary_timeframe=TimeFrame.D1),
        initial_capital=100_000.0,
        limits=TradingLimits(max_order_value=50_000.0),
    )

    bus = EventBus()
    rec = TradeRecorder(store, broker_name="paper", mode="paper", book=BOOK)
    rec.start(["AAPL", "MSFT"], 100_000.0, bus)
    # One closed trade (trades, daily P&L, performance) ...
    bus.publish(OrderEvent(order=broker.submit_order(Order("AAPL", OrderSide.BUY, 10))))
    rec.sync(broker)
    broker.set_price("AAPL", 110.0)
    bus.publish(OrderEvent(order=broker.close_position("AAPL")))
    rec.sync(broker)
    # ... one open position (positions, exposure) ...
    bus.publish(OrderEvent(order=broker.submit_order(Order("MSFT", OrderSide.BUY, 5))))
    rec.sync(broker)
    broker.set_price("MSFT", 405.0)
    # ... one pre-trade rejection (risk.recent_rejections) and activity entries.
    engine.gate.check(Order("MSFT", OrderSide.BUY, 1_000), 405.0, engine.portfolio_snapshot())
    engine.activity.record("order", "BUY 5 MSFT filled at 400.00", symbol="MSFT")
    engine.activity.record("blocked", "Blocked BUY 1000 MSFT: order value too large",
                           level="warning", symbol="MSFT")
    return engine, broker


@contextmanager
def build_stack(workdir: Path | None = None) -> Iterator[Stack]:
    """Yield a seeded :class:`Stack`; the database lives in ``workdir`` or a temp dir."""
    with tempfile.TemporaryDirectory() as tmp:
        db_path = (workdir or Path(tmp)) / "contract.db"
        store = TradingStore(f"sqlite:///{db_path}")
        try:
            engine, broker = _seed_trading(store)
            funding = FundingService(
                FundingStore(store.engine), SimulatedProvider(broker),
                available_cash=lambda: broker.get_account().cash,
                limits=FundingLimits(),
            )
            bank = funding.add_bank_account("Main", "1234")
            settings = ApiSettings(token=READ, control_token=CONTROL, funding_token=FUNDING)
            devices = DeviceRegistry(store.engine)
            from trading_ai.notify.webpush import PushStore
            push_store = PushStore(store.engine)
            push_store.create_tables()
            from trading_ai.controls import BoundedLimits, LimitOverrideStore
            limit_store = LimitOverrideStore(store.engine)
            limit_store.create_tables()
            controls = BoundedLimits(engine.limits, store=limit_store)
            from trading_ai.api.accounts import AccountsApi
            from trading_ai.storage.accounts import AccountsReader
            history = HistorySource(store, book=BOOK)
            accounts = AccountsApi(AccountsReader(store, funding_engine=store.engine), history)
            from trading_ai.execution import TcaStore
            from trading_ai.governance import (
                FillsRecordSource,
                GovernanceService,
                GovernanceStore,
                parse_policy,
            )
            gov_store = GovernanceStore(store.engine)
            gov_store.create_tables()
            governance = GovernanceService(
                gov_store, parse_policy({}),
                FillsRecordSource(store.engine, BOOK, capital_for=lambda sid: 100_000.0))
            app = create_app(engine, settings, history=history, accounts=accounts,
                             funding=funding, devices=devices,
                             explanations=ExplanationStore(store.engine, book=BOOK),
                             reports=(store.engine, BOOK), push=(push_store, None),
                             controls=controls,
                             governance=(governance, store.engine, BOOK),
                             tca=TcaStore(engine=store.engine, book=BOOK))
            client = TestClient(app, client=("127.0.0.1", 50000))
            yield Stack(app, client, engine, broker, funding, bank.account_id, devices)
        finally:
            store.dispose()


# ── OpenAPI ──────────────────────────────────────────────────

def openapi_schema(app: FastAPI) -> dict[str, Any]:
    """The server's OpenAPI document. The live app hides it (openapi_url=None); we build it here."""
    schema = app.openapi()
    schema["info"]["description"] = (
        "Generated by scripts/export_openapi.py. Do not edit; the server code is the source "
        "of truth. The live server does not serve this document.")
    return schema


# ── docs/mobile-api.md parsing ───────────────────────────────

_ROUTE = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE) (/api/v1/[A-Za-z0-9_/{}\-]+)")
_HEADING = re.compile(r"^#{2,4} .*?`(GET|POST) (/api/v1/[^`?\s]+)")


def normalise(path: str) -> str:
    """``/funding/transfers/{id}/confirm`` and ``.../{transfer_id}/...`` are the same route."""
    return re.sub(r"\{[^}]+\}", "{}", path.rstrip("/"))


def documented_routes(text: str) -> set[tuple[str, str]]:
    return {(m, normalise(p)) for m, p in _ROUTE.findall(text)}


def documented_examples(text: str) -> dict[tuple[str, str], str]:
    """The first ```json block under each route heading: {(method, path): json text}."""
    out: dict[tuple[str, str], str] = {}
    current: tuple[str, str] | None = None
    lines = iter(text.splitlines())
    for line in lines:
        m = _HEADING.match(line)
        if m:
            current = (m.group(1), normalise(m.group(2)))
            continue
        if line.startswith("#"):
            current = None
        elif line.strip() == "```json" and current is not None:
            block = []
            for inner in lines:
                if inner.strip() == "```":
                    break
                block.append(inner)
            out.setdefault(current, "\n".join(block))
            current = None
    return out


# ── example responses for the Android app ───────────────────

def capture_responses(stack: Stack) -> dict[str, Any]:
    """
    Call every phone route once, in an order that leaves the stack consistent,
    and return ``{snapshot name: JSON body}``. The Android test
    ``ContractSnapshotTest`` maps each name to the Kotlin model that parses it.
    """
    c = stack.client
    out: dict[str, Any] = {}

    def get(name: str, path: str) -> None:
        r = c.get(path, headers=auth(READ))
        assert r.status_code == 200, f"{path}: {r.status_code} {r.text}"
        out[name] = r.json()

    get("account", "/api/v1/account")
    get("positions", "/api/v1/positions")
    get("trades", "/api/v1/trades?limit=50")
    get("status", "/api/v1/status")
    get("risk", "/api/v1/risk")
    get("equity", "/api/v1/equity?range=all&points=300")
    get("pnl_daily", "/api/v1/pnl/daily?days=30")
    get("performance", "/api/v1/performance?range=all")
    get("activity", "/api/v1/activity?limit=50")
    get("forward", "/api/v1/forward")

    created = c.post("/api/v1/funding/transfers", headers=auth(FUNDING), json={
        "direction": "deposit", "amount": "250.00",
        "bank_account_id": stack.bank_account_id, "idempotency_key": "contract-0001"})
    assert created.status_code == 201, created.text
    tid, challenge = created.json()["transfer"]["transfer_id"], created.json()["challenge"]
    # Placeholder so random one-time challenges don't look like secrets to scanners.
    out["funding_transfer_created"] = {**created.json(), "challenge": "example-challenge"}

    wrong = c.post(f"/api/v1/funding/transfers/{tid}/confirm", headers=auth(FUNDING),
                   json={"challenge": challenge, "amount": "999.00"})
    assert wrong.status_code == 403, wrong.text
    out["error_confirmation_mismatch"] = {"status": 403, "body": wrong.json()}

    confirmed = c.post(f"/api/v1/funding/transfers/{tid}/confirm", headers=auth(FUNDING),
                       json={"challenge": challenge, "amount": "250.00"})
    assert confirmed.status_code == 200, confirmed.text
    out["funding_transfer_confirmed"] = confirmed.json()

    get("funding", "/api/v1/funding")
    get("funding_transfers", "/api/v1/funding/transfers?limit=50")

    paused = c.post("/api/v1/control/pause", headers=auth(CONTROL), json={"reason": "contract"})
    assert paused.status_code == 200, paused.text
    out["control_pause"] = paused.json()
    resumed = c.post("/api/v1/control/resume", headers=auth(CONTROL))
    assert resumed.status_code == 200, resumed.text
    out["control_resume"] = resumed.json()

    # Pairing by QR code: a one-time code becomes a device token.
    code = stack.devices.create_pairing_code("Contract phone", "read,control").code
    paired = c.post("/api/v1/pair", json={"code": code})
    assert paired.status_code == 201, paired.text
    device_token = paired.json()["token"]
    # Placeholder: the real token is random and would look like a secret to scanners.
    out["pair"] = {**paired.json(), "token": "example-device-token"}
    listed = c.get("/api/v1/devices", headers=auth(device_token))
    assert listed.status_code == 200, listed.text
    out["devices"] = listed.json()
    return out


def shape(value: Any) -> Any:
    """JSON type skeleton: keys and value kinds, list items merged, values dropped."""
    if isinstance(value, dict):
        return {k: shape(v) for k, v in sorted(value.items())}
    if isinstance(value, list):
        merged: Any = None
        for item in value:
            merged = merge_shapes(merged, shape(item))
        return [merged] if merged is not None else []
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int | float):
        return "number"
    if isinstance(value, str):
        return "string"
    return None  # JSON null: compatible with anything


def merge_shapes(a: Any, b: Any) -> Any:
    if a is None:
        return b
    if b is None:
        return a
    if isinstance(a, dict) and isinstance(b, dict):
        return {k: merge_shapes(a.get(k), b.get(k)) for k in sorted(a.keys() | b.keys())}
    if isinstance(a, list) and isinstance(b, list):
        return [merge_shapes(a[0] if a else None, b[0] if b else None)] if a or b else []
    return a


def shape_diff(expected: Any, actual: Any, where: str = "$") -> list[str]:
    """Human-readable differences between two shapes; null and [] match anything."""
    if expected is None or actual is None:
        return []
    if isinstance(expected, dict) and isinstance(actual, dict):
        diffs = [f"{where}.{k}: missing from the server response"
                 for k in expected.keys() - actual.keys()]
        diffs += [f"{where}.{k}: new in the server response (regenerate snapshots)"
                  for k in actual.keys() - expected.keys()]
        for k in expected.keys() & actual.keys():
            diffs += shape_diff(expected[k], actual[k], f"{where}.{k}")
        return sorted(diffs)
    if isinstance(expected, list) and isinstance(actual, list):
        if not expected or not actual:
            return []
        return shape_diff(expected[0], actual[0], f"{where}[]")
    if type(expected) is not type(actual) or expected != actual:
        return [f"{where}: was {expected!r}, now {actual!r}"]
    return []
