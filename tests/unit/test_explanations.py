"""Plain-words trade explanations (phase 2 W4): text rules, storage, API routes."""

from __future__ import annotations

import json
import unicodedata
from datetime import UTC, datetime

import pytest
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import insert, select

from trading_ai.api.explanations import explanations_router
from trading_ai.core.models import (
    MarketRegime,
    Order,
    OrderSide,
    Signal,
    SignalComponent,
    SignalDirection,
)
from trading_ai.explainability.plain import (
    MAX_BYTES,
    MAX_COMPONENTS,
    clean_text,
    describe_exit,
    exit_kind,
    explain_entry,
)
from trading_ai.risk.risk_manager import RiskCheckResult, RiskCheckStatus
from trading_ai.storage import schema as s
from trading_ai.storage.explanations import ExplanationStore, explanations
from trading_ai.storage.store import TradingStore

NOW = datetime(2026, 12, 18, 15, 30, tzinfo=UTC)


def _signal(direction: SignalDirection = SignalDirection.LONG, n: int = 3,
            rationale: str = "RSI=28 (oversold) 📉") -> Signal:
    comps = tuple(
        SignalComponent(f"Source{i}", direction if i % 3 else SignalDirection.NEUTRAL,
                        0.3 + (i % 7) / 10, f"{rationale} #{i}")
        for i in range(n)
    )
    return Signal(symbol="AAPL", direction=direction, confidence=0.72, components=comps,
                  regime=MarketRegime.TRENDING_BULL, timestamp=NOW, risk_reward=2.0,
                  stop_loss=95.0, take_profit=110.0, entry_price=100.0)


def _order(signal: Signal, side: OrderSide = OrderSide.BUY, cid: str | None = "tai-abc") -> Order:
    return Order(symbol=signal.symbol, side=side, quantity=10, client_id=cid,
                 signal_id=signal.signal_id, strategy_id="composite",
                 stop_loss=signal.stop_loss, take_profit=signal.take_profit)


def _risk(order: Order, adjustments: dict[str, str] | None = None) -> RiskCheckResult:
    return RiskCheckResult(status=RiskCheckStatus.MODIFIED if adjustments else RiskCheckStatus.APPROVED,
                           order=order, adjustments=adjustments or {})


def _all_text(data: object) -> list[str]:
    if isinstance(data, str):
        return [data]
    if isinstance(data, dict):
        return [t for v in data.values() for t in _all_text(v)]
    if isinstance(data, list):
        return [t for v in data for t in _all_text(v)]
    return []


def _assert_plain(text: str) -> None:
    for ch in text:
        cat = unicodedata.category(ch)
        assert cat[0] != "C", f"control/format char {ch!r} in {text!r}"
        assert cat != "So", f"symbol {ch!r} in {text!r}"
        assert not (0x1F000 <= ord(ch) <= 0x1FAFF), f"emoji {ch!r} in {text!r}"


# ── plain text ───────────────────────────────────────────────

def test_clean_text_strips_emoji_glyphs_and_control_chars() -> None:
    raw = "🟢 BUY\x00 AAPL ↑ [████░░] 70%\n\tRSI\u200b ⚡️ café £5 <30"
    out = clean_text(raw)
    assert out == "BUY AAPL [] 70% RSI café £5 <30"
    _assert_plain(out)


def test_clean_text_limit_adds_ellipsis() -> None:
    assert clean_text("a" * 50, 10) == "aaaaaaa..."


def test_entry_explanation_reads_plainly() -> None:
    sig = _signal()
    order = _order(sig)
    data = explain_entry(sig, order, _risk(order, {"quantity": "reduced 12 → 10 (5% cap)"}))
    assert data["headline"] == "Bought 10 AAPL because 2 of 3 signals pointed up (72% confidence)."
    assert data["action"] == "buy" and data["side"] == "buy"
    assert data["confidence_label"] == "high"
    assert data["regime_text"] == "The market was trending up."
    assert data["risk"]["stop_loss"] == 95.0
    assert any("falls to 95.00" in t for t in data["risk_text"])
    assert any("reaches 110.00" in t for t in data["risk_text"])
    assert data["risk"]["adjustments"] == ["quantity: reduced 12 10 (5% cap)"]
    strengths = [r["strength"] for r in data["reasons"]]
    assert strengths == sorted(strengths, reverse=True)
    for t in _all_text(data):
        _assert_plain(t)


def test_short_entry_wording() -> None:
    sig = _signal(SignalDirection.SHORT)
    data = explain_entry(sig, _order(sig, OrderSide.SELL))
    assert data["action"] == "sell_short"
    assert data["headline"].startswith("Sold short 10 AAPL because 2 of 3 signals pointed down")
    assert any("rises to 95.00" in t for t in data["risk_text"])


def test_no_components_still_explains() -> None:
    sig = _signal(n=0)
    assert "the model expected the price to go up" in explain_entry(sig, _order(sig))["headline"]


def test_caps_components_and_size() -> None:
    sig = _signal(n=60, rationale="x" * 500)
    data = explain_entry(sig, _order(sig), _risk(_order(sig), {f"k{i}": "v" * 200 for i in range(30)}))
    assert len(data["reasons"]) <= MAX_COMPONENTS
    assert len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()) <= MAX_BYTES


@pytest.mark.parametrize(("notes", "kind"), [
    ("stop-loss 95.0000 hit at 94.8000", "stop"),
    ("take-profit 110.0000 hit at 110.2000", "target"),
    ("reversal signal", "signal"),
    ("close_all", "kill"),
    ("position close", "manual"),
    ("", "unknown"),
    (None, "unknown"),
])
def test_exit_kinds(notes: str | None, kind: str) -> None:
    assert exit_kind(notes) == kind
    _assert_plain(describe_exit(notes)["text"])


# ── storage ──────────────────────────────────────────────────

@pytest.fixture
def db(tmp_path) -> TradingStore:  # type: ignore[no-untyped-def]
    return TradingStore(f"sqlite:///{tmp_path / 'trading.db'}")


def _add_trade(db: TradingStore, signal_id: str | None, exit_notes: str) -> None:
    with db.engine.begin() as conn:
        conn.execute(insert(s.orders).values(
            order_id="exit-1", run_id="r", book="paper-r", broker="paper", mode="paper",
            symbol="AAPL", side="sell", order_type="market", quantity=10, status="filled",
            filled_qty=10, filled_price=94.8, notes=exit_notes, created_at=NOW, updated_at=NOW))
        conn.execute(insert(s.trades).values(
            trade_id="fill-9:close", run_id="r", book="paper-r", broker="paper", mode="paper",
            symbol="AAPL", side="buy", quantity=10, entry_price=100.0, exit_price=94.8,
            entry_time=NOW, exit_time=NOW, gross_pnl=-52.0, net_pnl=-52.0,
            signal_id=signal_id, exit_order_id="exit-1"))


def test_save_and_get(db: TradingStore) -> None:
    store = ExplanationStore(db.engine, book="paper-r")
    sig = _signal()
    order = _order(sig)
    assert store.save(sig, order, _risk(order)) == "tai-abc"
    got = store.get("tai-abc")
    assert got is not None
    assert got["explanation_id"] == "tai-abc" and got["exit"] is None
    assert got["headline"].startswith("Bought 10 AAPL")
    assert store.get("nope") is None
    with db.engine.connect() as conn:
        row = conn.execute(select(explanations)).mappings().one()
    assert row["book"] == "paper-r" and row["signal_id"] == sig.signal_id


def test_save_is_idempotent_and_never_raises(db: TradingStore) -> None:
    store = ExplanationStore(db.engine)
    sig = _signal()
    assert store.save(sig, _order(sig)) == "tai-abc"
    assert store.save(sig, _order(sig)) == "tai-abc"            # retried submit
    assert store.save(sig, _order(sig, cid=None)) is None       # no client id
    with db.engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE explanations")
    assert store.save(sig, _order(sig, cid="tai-x")) is None    # error logged, not raised


def test_for_trade_adds_exit_reason(db: TradingStore) -> None:
    store = ExplanationStore(db.engine)
    sig = _signal()
    store.save(sig, _order(sig))
    _add_trade(db, sig.signal_id, "stop-loss 95.0000 hit at 94.8000")
    got = store.for_trade("fill-9:close")
    assert got is not None
    assert got["trade_id"] == "fill-9:close"
    assert got["exit"]["kind"] == "stop"
    assert got["exit"]["net_pnl"] == -52.0
    assert got["exit"]["at"].endswith("+00:00")
    assert store.for_trade("unknown") is None
    assert store.ids_for_signals([sig.signal_id, None, "other"]) == {sig.signal_id: "tai-abc"}


def test_for_trade_without_explanation_is_none(db: TradingStore) -> None:
    store = ExplanationStore(db.engine)
    _add_trade(db, "sig-never-explained", "reversal signal")
    assert store.for_trade("fill-9:close") is None


# ── API ──────────────────────────────────────────────────────

def _require_read(authorization: str = Header("")) -> None:
    if authorization != "Bearer good":
        raise HTTPException(401, "unauthorised")


@pytest.fixture
def client(db: TradingStore) -> TestClient:
    store = ExplanationStore(db.engine)
    sig = _signal()
    store.save(sig, _order(sig))
    _add_trade(db, sig.signal_id, "close_all")
    app = FastAPI()
    app.include_router(explanations_router(store, dependencies=[Depends(_require_read)]))
    return TestClient(app)


AUTH = {"Authorization": "Bearer good"}


def test_api_order_and_trade_routes(client: TestClient) -> None:
    r = client.get("/api/v1/orders/tai-abc/explanation", headers=AUTH)
    assert r.status_code == 200
    body = r.json()
    assert body["explanation_id"] == "tai-abc" and body["exit"] is None
    assert body["reasons"][0]["direction"] in {"up", "down", "neutral", "close"}

    r = client.get("/api/v1/trades/fill-9:close/explanation", headers=AUTH)
    assert r.status_code == 200
    assert r.json()["exit"]["kind"] == "kill"
    for t in _all_text(r.json()):
        _assert_plain(t)


def test_api_404_and_auth(client: TestClient) -> None:
    assert client.get("/api/v1/orders/missing/explanation", headers=AUTH).status_code == 404
    assert client.get("/api/v1/trades/missing/explanation", headers=AUTH).json() == {
        "detail": "no explanation"}
    assert client.get("/api/v1/orders/tai-abc/explanation").status_code == 401
