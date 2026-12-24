"""Promotion gates and step-up approvals (governance package)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect
from sqlalchemy.pool import StaticPool

from trading_ai.api.devices import Authorizer, DeviceRegistry
from trading_ai.governance import (
    GovernanceError,
    GovernanceService,
    GovernanceStore,
    PolicyError,
    Stage,
    build_record,
    evaluate,
    load_policy,
    mode_for,
    parse_policy,
    seed_stage,
)
from trading_ai.governance.ledger import Fill
from trading_ai.governance.proof import Check, Verdict
from trading_ai.governance.record import FillsRecordSource, StrategyRecord
from trading_ai.governance.router import governance_router
from trading_ai.governance.service import breach_reason
from trading_ai.governance.store import _v8_governance
from trading_ai.strategies.base import StrategyMode
from trading_ai.strategies.registry import StrategySpec

T0 = datetime(2026, 11, 2, 15, 0, tzinfo=UTC)   # a Monday
PROVEN = Verdict((Check("cash", True, "Beat cash."),))


class Clock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class Audit:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str, str | None, dict]] = []

    def record(self, actor, action, result="ok", target=None, **detail):  # type: ignore[no-untyped-def]
        self.rows.append((actor, action, result, target, detail))

    def actions(self) -> list[str]:
        return [f"{a}:{r}" for _, a, r, _, _ in self.rows]


def fill(ts: datetime, sid: str, sym: str, side: str, qty: float, px: float, comm: float = 0.0) -> Fill:
    return Fill(ts, sid, sym, side, Decimal(str(qty)), Decimal(str(px)), Decimal(str(comm)))


def rec(returns: list[float], days: int | None = None, trades: int = 50, commission: float = 1.0,
        notional: float = 10_000.0, sim: dict[date, float] | None = None) -> StrategyRecord:
    start = date(2026, 1, 1)
    daily = tuple((start + timedelta(days=i), r) for i, r in enumerate(returns))
    return StrategyRecord("s", T0, days if days is not None else len(returns), trades, daily,
                          commission=commission, notional=notional, sim=sim)


# ── lifecycle ─────────────────────────────────────────────────

def test_stages_step_one_at_a_time_and_map_to_modes() -> None:
    assert Stage.RESEARCH.next() is Stage.SHADOW
    assert Stage.LIVE_FULL.next() is None
    assert Stage.LIVE_SMALL.value == "live-small"        # wire format the app uses
    assert mode_for(Stage.RESEARCH) is None
    assert mode_for(Stage.PAPER) is StrategyMode.PAPER
    assert mode_for(Stage.LIVE_SMALL) is StrategyMode.LIVE


def test_nothing_is_seeded_into_a_live_stage() -> None:
    assert seed_stage(StrategyMode.LIVE) is Stage.PAPER
    assert seed_stage(StrategyMode.SHADOW) is Stage.SHADOW
    assert seed_stage(StrategyMode.LIVE, enabled=False) is Stage.RESEARCH


# ── policy ────────────────────────────────────────────────────

def test_shipped_policy_loads() -> None:
    p = load_policy()
    assert p.live_small_cap == 0.05
    assert p.gates_for(Stage.LIVE_SMALL)["min_trades"] == 30
    assert p.demotion[Stage.LIVE_SMALL].to is Stage.PAPER


@pytest.mark.parametrize("raw", [
    {"gates": {"paper": {"min_dayz": 3}}},                       # typo must not switch a gate off
    {"gates": {"paper": {"min_days": "five"}}},
    {"gates": {"live_small": {"max_drawdown": 1.5}}},
    {"gates": {"research": {}}},
    {"demotion": {"paper": {"to": "live_small"}}},             # demotion must go down
    {"unknown": 1},
    {"live_small_cap": 2},
])
def test_policy_is_strict(raw: dict) -> None:
    with pytest.raises(PolicyError):
        parse_policy(raw)


# ── gates and records ─────────────────────────────────────────

def test_missing_evidence_fails_the_gate() -> None:
    results = evaluate(rec([0.01] * 3), {"min_sharpe": 0.5, "max_tracking_error": 0.05})
    assert [r.passed for r in results] == [False, False]
    assert all(r.note for r in results)


def test_gates_compare_in_the_right_direction() -> None:
    good = [0.002, 0.001, 0.003, -0.001, 0.002] * 8
    sim = {date(2026, 1, 1) + timedelta(days=i): r for i, r in enumerate(good)}
    r = rec(good, days=40, sim=sim)
    results = {g.name: g for g in evaluate(r, load_policy().gates_for(Stage.LIVE_SMALL))}
    assert results["min_days"].passed and results["min_trades"].passed
    assert results["min_sharpe"].passed and results["min_sharpe"].comparison == "gte"
    assert results["max_drawdown"].passed and results["max_drawdown"].comparison == "lte"
    assert results["max_tracking_error"].value == pytest.approx(0.0)
    assert results["max_cost_bps"].value == pytest.approx(1.0)


def test_record_from_fills_is_out_of_sample_and_counts_flat_days() -> None:
    since = T0 + timedelta(days=7)                              # next Monday
    fills = [
        fill(T0, "a", "SPY", "buy", 10, 100),                    # before the stage: sets up a position
        fill(since + timedelta(days=1), "a", "SPY", "sell", 10, 110, comm=1),   # Tue: +100 - 1
        fill(since + timedelta(days=2), "b", "SPY", "buy", 1, 120),             # other strategy
    ]
    now = since + timedelta(days=4)                             # Friday
    r = build_record(fills, "a", since, now, capital=10_000)
    assert r.trades == 1 and r.days == 4
    assert len(r.daily) == 5                                    # Mon..Fri, flat days included
    # Position carried in is marked at the last pre-stage price (100), so the stage earned 99.
    assert r.net_pnl == pytest.approx(99.0)
    assert sum(r.returns) == pytest.approx(0.0099)
    assert r.cost_bps == pytest.approx(1 / 1100 * 1e4)


def test_breach_reasons() -> None:
    rule = load_policy().demotion[Stage.LIVE_SMALL]
    assert breach_reason(rec([0.0, -0.05]), rule) is not None      # daily loss 5% > 3%
    assert breach_reason(rec([0.001] * 20), rule) is None


# ── service workflow ──────────────────────────────────────────

class FakeRecords:
    def __init__(self) -> None:
        self.by_id: dict[str, StrategyRecord] = {}

    def record(self, strategy_id: str, since: datetime, now: datetime) -> StrategyRecord:
        return self.by_id.get(strategy_id, rec([], days=(now - since).days, trades=0, notional=0))


SPECS = {
    "composite": StrategySpec(id="composite", kind="composite", mode=StrategyMode.LIVE),
    "ma": StrategySpec(id="ma", kind="ma_cross", mode=StrategyMode.SHADOW),
}


@pytest.fixture
def env():  # type: ignore[no-untyped-def]
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    store = GovernanceStore(engine)
    store.create_tables()
    clock, audit, records, alerts = Clock(), Audit(), FakeRecords(), []
    svc = GovernanceService(store, load_policy(), records, SPECS, audit=audit,
                            notify=lambda t, m: alerts.append(t), clock=clock,
                            proof=lambda: PROVEN)    # the proof has its own tests
    svc.sync()
    return svc, clock, audit, records, alerts


def test_sync_seeds_once(env) -> None:  # type: ignore[no-untyped-def]
    svc, _, audit, _, _ = env
    assert svc.stage_of("composite") is Stage.PAPER
    assert svc.stage_of("ma") is Stage.SHADOW
    assert svc.sync() == []
    assert audit.actions().count("governance.seed:ok") == 2


def test_request_refused_until_gates_pass(env) -> None:  # type: ignore[no-untyped-def]
    svc, clock, audit, _, _ = env
    with pytest.raises(GovernanceError) as e:
        svc.request_promotion("ma", "device:1")                 # paper needs 5 days in shadow
    assert e.value.code == "gates_not_met"
    assert "governance.request:refused" in audit.actions()
    clock.now += timedelta(days=6)
    req = svc.request_promotion("ma", "device:1")
    assert (req.from_stage, req.to_stage, req.status) == (Stage.SHADOW, Stage.PAPER, "pending")
    assert svc.view("ma")["request"]["request_id"] == req.request_id


def test_full_step_up_with_confirmation(env) -> None:  # type: ignore[no-untyped-def]
    svc, clock, audit, records, alerts = env
    clock.now += timedelta(days=6)
    req = svc.request_promotion("ma", "device:1")
    with pytest.raises(GovernanceError) as e:
        svc.approve("ma", req.request_id, "live-small", "device:1")   # wrong typed-back stage
    assert e.value.code == "confirm_mismatch"
    with pytest.raises(GovernanceError):
        svc.approve("composite", req.request_id, "paper", "device:1")  # request of another strategy
    out = svc.approve("ma", req.request_id, "paper", "device:1")
    assert out["stage"] == "paper" and out["request"] is None
    with pytest.raises(GovernanceError) as e:
        svc.approve("ma", req.request_id, "paper", "device:1")         # can't approve twice
    assert e.value.code == "request_approved"
    assert "governance.approve:ok" in audit.actions()
    assert any("Promoted" in a for a in alerts)
    assert [t["kind"] for t in svc.store.transitions("ma")] == ["promote", "seed"]


def test_live_small_needs_record_and_is_capped(env) -> None:  # type: ignore[no-untyped-def]
    svc, clock, _, records, alerts = env
    clock.now += timedelta(days=30)
    good = [0.002, 0.001, 0.003, -0.001, 0.002] * 8
    sim = {date(2026, 1, 1) + timedelta(days=i): r for i, r in enumerate(good)}
    records.by_id["composite"] = rec(good, days=30, sim=sim)
    g = svc.gates("composite")
    assert g["next_stage"] == "live-small" and g["ready"] is True
    req = svc.request_promotion("composite", "device:1")
    # The record gets worse before approval: the gate is checked again.
    records.by_id["composite"] = rec([0.01, -0.2] * 20, days=30, sim=sim)
    with pytest.raises(GovernanceError) as e:
        svc.approve("composite", req.request_id, "live-small", "device:1")
    assert e.value.code == "gates_not_met"
    records.by_id["composite"] = rec(good, days=30, sim=sim)
    out = svc.approve("composite", req.request_id, "live-small", "device:1")
    assert out["capital_cap"] == 0.05
    assert svc.budget_for("composite", 1.0) == 0.05
    assert svc.mode_for("composite") is StrategyMode.LIVE
    assert any("Capped at 5%" in a or "Promoted" in a for a in alerts)


def test_reject_and_expiry(env) -> None:  # type: ignore[no-untyped-def]
    svc, clock, audit, _, _ = env
    clock.now += timedelta(days=6)
    req = svc.request_promotion("ma", "device:1")
    out = svc.reject("ma", req.request_id, "paper", "device:1", "not yet")
    assert out["stage"] == "shadow" and out["request"] is None
    req2 = svc.request_promotion("ma", "device:1")
    clock.now += timedelta(hours=25)
    assert svc.view("ma")["request"] is None
    assert svc.store.request(req2.request_id).status == "expired"  # type: ignore[union-attr]
    assert "governance.expire:ok" in audit.actions()


def test_new_request_supersedes_old_one(env) -> None:  # type: ignore[no-untyped-def]
    svc, clock, _, _, _ = env
    clock.now += timedelta(days=6)
    a = svc.request_promotion("ma", "device:1")
    b = svc.request_promotion("ma", "device:1")
    assert svc.store.request(a.request_id).status == "superseded"  # type: ignore[union-attr]
    assert svc.view("ma")["request"]["request_id"] == b.request_id


def test_auto_demotion_on_breach(env) -> None:  # type: ignore[no-untyped-def]
    svc, clock, audit, records, alerts = env
    records.by_id["composite"] = rec([0.0, -0.3])             # paper rule: drawdown > 20%
    out = svc.check_breaches()
    assert [(d.strategy_id, d.to_stage) for d in out] == [("composite", Stage.SHADOW)]
    assert svc.stage_of("composite") is Stage.SHADOW
    assert any("Auto-demoted" in a for a in alerts)
    assert svc.check_breaches() == []                            # shadow has no demotion rule


def test_manual_demote_only_goes_down_and_closes_requests(env) -> None:  # type: ignore[no-untyped-def]
    svc, clock, _, _, _ = env
    with pytest.raises(GovernanceError):
        svc.demote("ma", "device:1", "paper")
    clock.now += timedelta(days=6)
    req = svc.request_promotion("ma", "device:1")
    svc.demote("ma", "device:1", "research", "pause it")
    assert svc.stage_of("ma") is Stage.RESEARCH
    assert svc.store.request(req.request_id).status == "superseded"  # type: ignore[union-attr]
    assert svc.mode_for("ma") is None


def test_v8_step_creates_tables_idempotently() -> None:
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        _v8_governance(conn)
        _v8_governance(conn)
    names = set(inspect(engine).get_table_names())
    assert {"governance_strategies", "governance_requests", "governance_transitions"} <= names


def test_fills_record_source_reads_the_database() -> None:
    from trading_ai.storage import schema as s
    engine = create_engine("sqlite://")
    s.metadata.create_all(engine)
    with engine.begin() as conn:
        for i, (side, px) in enumerate([("buy", 100.0), ("sell", 105.0)]):
            conn.execute(s.fills.insert().values(
                fill_id=f"f{i}", order_id=f"o{i}", run_id="r", book="paper:test", broker="paper",
                symbol="SPY", side=side, quantity=10.0, price=px, commission=0.5, strategy_id="a",
                timestamp=(T0 + timedelta(days=i)).replace(tzinfo=None)))
    src = FillsRecordSource(engine, "paper:test", capital_for=lambda sid: 10_000.0)
    r = src.record("a", T0 - timedelta(days=1), T0 + timedelta(days=3))
    assert r.trades == 2 and r.net_pnl == pytest.approx(49.0)


# ── HTTP routes ───────────────────────────────────────────────

READ, CONTROL = "r" * 32, "c" * 32


@pytest.fixture
def client(env):  # type: ignore[no-untyped-def]
    svc, clock, *_ = env
    authz = Authorizer(DeviceRegistry(svc.store.engine), read_token=READ, control_token=CONTROL)
    app = FastAPI()
    app.include_router(governance_router(svc, authz, attribution=lambda: {"total_net_pnl": 0.0}))
    return TestClient(app, client=("127.0.0.1", 5000)), clock


def h(tok: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tok}"}


def test_routes_follow_the_app_contract(client) -> None:  # type: ignore[no-untyped-def]
    c, clock = client
    r = c.get("/api/v1/strategies", headers=h(READ))
    assert r.status_code == 200
    by_id = {s["id"]: s for s in r.json()["strategies"]}
    assert by_id["ma"]["stage"] == "shadow" and by_id["ma"]["next_stage"] == "paper"
    assert by_id["composite"]["next_stage"] == "live-small" and by_id["composite"]["capital_cap"] == 0.05

    g = c.get("/api/v1/strategies/ma/gates", headers=h(READ)).json()
    assert g["ready"] is False and g["gates"][0]["comparison"] == "gte"
    assert c.get("/api/v1/strategies/nope/gates", headers=h(READ)).status_code == 404

    # Writes need the control scope, before the body is even looked at.
    assert c.post("/api/v1/strategies/ma/promotion/request", headers=h(READ)).status_code == 403
    r = c.post("/api/v1/strategies/ma/promotion/request", headers=h(CONTROL), json={})
    assert r.status_code == 409 and r.headers["X-Error-Code"] == "gates_not_met"

    clock.now += timedelta(days=6)
    req = c.post("/api/v1/strategies/ma/promotion/request", headers=h(CONTROL), json={}).json()
    assert req["to_stage"] == "paper" and req["status"] == "pending"
    bad = c.post("/api/v1/strategies/ma/promotion/approve", headers=h(CONTROL),
                 json={"request_id": req["request_id"], "to_stage": "live-full"})
    assert bad.status_code == 422
    ok = c.post("/api/v1/strategies/ma/promotion/approve", headers=h(CONTROL),
                json={"request_id": req["request_id"], "to_stage": "paper"})
    assert ok.status_code == 200 and ok.json()["stage"] == "paper"

    hist = c.get("/api/v1/strategies/ma/history", headers=h(READ)).json()
    assert [t["kind"] for t in hist["transitions"]] == ["promote", "seed"]
    d = c.post("/api/v1/strategies/ma/demote", headers=h(CONTROL), json={"reason": "test"})
    assert d.status_code == 200 and d.json()["stage"] == "shadow"
    assert c.get("/api/v1/strategies/attribution", headers=h(READ)).json() == {"total_net_pnl": 0.0}


# ── open positions are valued at market ───────────────────────

def _bought_and_falling(closes: dict[date, float], now: datetime, **kw):  # type: ignore[no-untyped-def]
    fills = [fill(T0, "a", "AAPL", "buy", 10, 100)]
    marks = {d: {"AAPL": Decimal(str(p))} for d, p in closes.items()}
    return build_record(fills, "a", T0, now, 10_000, closes=marks, **kw)


def test_an_open_loss_counts_against_the_gates() -> None:
    week = {T0.date() + timedelta(days=i): p for i, p in enumerate((100, 90, 80, 80, 70))}
    record = _bought_and_falling(week, T0 + timedelta(days=4))
    assert record.unpriced is None and record.max_drawdown() == pytest.approx(1 - 0.99 ** 3)
    assert not evaluate(record, {"max_drawdown": 0.02})[0].passed
    assert breach_reason(record, load_policy().demotion[Stage.LIVE_SMALL]) is None
    assert record.net_pnl == pytest.approx(-300)


@pytest.mark.parametrize("closes", [{}, {T0.date(): 100.0},          # none, or stale
                                    {T0.date() + timedelta(days=i): 100.0 for i in (0, 1, 3, 4)}])
def test_a_missing_or_stale_price_fails_the_value_gates(closes: dict[date, float]) -> None:
    record = _bought_and_falling(closes, T0 + timedelta(days=4))
    results = evaluate(record, {"min_sharpe": -10, "min_psr": 0, "max_drawdown": 1, "min_days": 1})
    by_name = {g.name: g for g in results}
    assert by_name["min_days"].passed
    for name in ("min_sharpe", "min_psr", "max_drawdown"):
        assert not by_name[name].passed and "AAPL" in (by_name[name].note or "")


def test_today_needs_a_current_price_or_the_last_close() -> None:
    closes = {T0.date() + timedelta(days=i): 100.0 for i in range(4)}
    friday = T0 + timedelta(days=4)
    assert _bought_and_falling(closes, friday).unpriced is None       # session may be running
    today = _bought_and_falling(closes, friday, marks_now={"AAPL": Decimal(50)})
    assert today.max_drawdown() == pytest.approx(0.05)


def test_shares_held_into_a_stage_start_from_the_close_before() -> None:
    closes = {T0.date() - timedelta(days=3): {"AAPL": Decimal(80)},   # the Friday before
              T0.date(): {"AAPL": Decimal(80)}}
    fills = [fill(T0 - timedelta(days=10), "a", "AAPL", "buy", 10, 100)]
    record = build_record(fills, "a", T0, T0, 10_000, closes=closes)
    assert record.unpriced is None and record.net_pnl == pytest.approx(0)


def test_only_recently_saved_prices_are_current() -> None:
    from trading_ai.governance.ledger import fresh_marks
    from trading_ai.storage.store import TradingStore

    db = TradingStore("sqlite:///:memory:").engine
    from trading_ai.storage import schema as s
    with db.begin() as conn:
        for sym, age in (("AAPL", 1), ("MSFT", 100)):
            conn.execute(s.positions.insert().values(
                book="b", symbol=sym, broker="paper", side="buy", quantity=1, avg_entry_price=1,
                last_price=5, updated_at=T0 - timedelta(hours=age)))
    assert set(fresh_marks(db, "b", T0)) == {"AAPL"}
