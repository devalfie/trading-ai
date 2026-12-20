"""
End-to-end: deposits and withdrawals on a --paper-book, then a restart on
the same database (new broker, engine, recorder, API objects).
"""

from __future__ import annotations

import pytest

from tests.e2e.conftest import Checked
from tests.e2e.harness import READ_TOKEN, PriceFeed, StackConfig, check_invariants
from trading_ai.core.models import SignalDirection
from trading_ai.storage import schema as storage_schema

LONG = SignalDirection.LONG


def test_deposit_and_withdrawal_move_cash_but_not_pnl(system: Checked, feed: PriceFeed) -> None:
    s = system.stack
    s.cycle(feed)
    start_cash = s.broker.get_account().cash

    # Read and control tokens can't move money.
    for token in (READ_TOKEN, s.settings.control_token or ""):
        r = s.client.post("/api/v1/funding/transfers", headers=s.auth(token), json={
            "direction": "deposit", "amount": "10.00", "bank_account_id": s.bank_account(),
            "idempotency_key": "nope-nope-nope"})
        assert r.status_code == 403

    dep = s.transfer("deposit", 5_000)
    assert dep["status"] == "settled"
    s.cycle(feed)
    system.check()
    assert s.broker.get_account().cash == pytest.approx(start_cash + 5_000)

    wd = s.transfer("withdrawal", 1_000)
    assert wd["status"] == "settled"
    s.cycle(feed)
    system.check()
    assert s.broker.get_account().cash == pytest.approx(start_cash + 4_000)

    summary = s.get("/api/v1/funding")
    assert summary["net_deposited"] == pytest.approx(4_000)
    assert summary["pending_deposits"] == 0 and summary["pending_withdrawals"] == 0
    assert {t["direction"] for t in s.get("/api/v1/funding/transfers")} == {"deposit", "withdrawal"}

    # Money in/out is not profit or loss, and doesn't trip the breaker.
    perf = s.get("/api/v1/performance")
    assert perf["net_deposits"] == pytest.approx(4_000)
    assert abs(perf["total_pnl"]) < 1.0, perf
    assert s.get("/api/v1/risk")["circuit_breaker"]["tripped"] is False
    today = s.get("/api/v1/pnl/daily", days=1)[0]
    assert today["net_flows"] == pytest.approx(4_000) and abs(today["pnl"]) < 1.0

    actions = {e["action"] for e in s.funding_store.audit_entries(50, "funding.")}
    assert {"funding.deposit.request", "funding.withdrawal.request",
            "funding.confirm", "funding.settle"} <= actions


def test_withdrawal_larger_than_cash_is_refused(system: Checked, feed: PriceFeed) -> None:
    s = system.stack
    s.cycle(feed)
    cash = s.broker.get_account().cash
    h = s.auth(s.settings.funding_token or "")
    # Over the per-transfer limit (1,000 by default) is refused at request time.
    r = s.client.post("/api/v1/funding/transfers", headers=h, json={
        "direction": "withdrawal", "amount": f"{cash + 1:.2f}",
        "bank_account_id": s.bank_account(), "idempotency_key": "too-much-0001"})
    assert r.status_code in (400, 403, 409, 422), r.text
    s.cycle(feed)
    system.check()
    assert s.broker.get_account().cash == pytest.approx(cash)


def test_restart_restores_account_exits_and_reconciles(system: Checked, feed: PriceFeed) -> None:
    s = system.stack
    s.generators["AAPL"].push(LONG, stop_pct=0.02, reward_risk=3.0)
    s.generators["MSFT"].push(LONG, stop_pct=0.04, reward_risk=2.0)
    s.cycle(feed)
    s.transfer("deposit", 2_500)
    s.cycle(feed)
    system.check()

    before_positions = {p.symbol: (p.quantity, p.avg_entry_price) for p in s.broker.get_positions()}
    before_cash = s.broker.get_account().cash
    before_levels = {sym: s.engine.exits.levels(sym) for sym in before_positions}
    with s.store.engine.connect() as conn:
        fills_before = conn.execute(storage_schema.fills.select()).all()
    assert len(before_positions) == 2

    s = system.restart()

    # Paper account restored from the database.
    assert s.restored
    assert s.broker.get_account().cash == pytest.approx(before_cash)
    after = {p.symbol: (p.quantity, p.avg_entry_price) for p in s.broker.get_positions()}
    assert after.keys() == before_positions.keys()
    for sym, (qty, px) in before_positions.items():
        assert after[sym][0] == pytest.approx(qty) and after[sym][1] == pytest.approx(px)
    # Saved stop/target levels are enforced again.
    for sym, lv in before_levels.items():
        got = s.engine.exits.levels(sym)
        assert got is not None and lv is not None
        assert got.stop_loss == pytest.approx(lv.stop_loss)
        assert got.take_profit == pytest.approx(lv.take_profit)
    # Recorded history and the restored broker agree.
    assert s.startup_report.ok, s.startup_report.issues()

    s.cycle(feed)
    system.check()
    status = s.get("/api/v1/status")
    assert status["reconciliation_ok"] is True and status["paused"] is False
    with s.store.engine.connect() as conn:
        fills_after = conn.execute(storage_schema.fills.select()).all()
    assert len(fills_after) == len(fills_before), "restart must not duplicate fills"
    # Funding carried over and wasn't applied a second time.
    assert s.get("/api/v1/funding")["net_deposited"] == pytest.approx(2_500)
    assert s.broker.get_account().cash == pytest.approx(before_cash)

    # The restored stop still fires, and the trade uses the original entry.
    result = s.cycle(feed, moves={"AAPL": -0.05})
    system.check()
    assert "AAPL" in result.exits
    trade = s.get("/api/v1/trades")["items"][0]
    assert trade["symbol"] == "AAPL"
    assert trade["entry_price"] == pytest.approx(before_positions["AAPL"][1])

    # A second restart with no activity in between changes nothing.
    cash = s.broker.get_account().cash
    s = system.restart()
    s.cycle(feed)
    system.check()
    assert s.broker.get_account().cash == pytest.approx(cash)
    assert [p.symbol for p in s.broker.get_positions()] == ["MSFT"]


def test_kill_then_restart_stays_flat(system: Checked, feed: PriceFeed) -> None:
    s = system.stack
    s.generators["AAPL"].push(LONG)
    s.cycle(feed)
    system.kill()
    s.cycle(feed)
    system.check()
    s = system.restart()
    s.cycle(feed)
    system.check()
    assert s.broker.get_positions() == []
    assert s.startup_report.ok


def test_paper_short_is_a_real_position(make_system, feed: PriceFeed) -> None:  # type: ignore[no-untyped-def]
    system = make_system(StackConfig(allow_short=True))
    s = system.stack
    equity = s.broker.get_account().equity
    s.generators["MSFT"].push(SignalDirection.SHORT)
    s.cycle(feed, moves={"MSFT": 0.0})
    pos = s.broker.get_position("MSFT")
    assert pos is not None and pos.side.value == "sell", "short should be a sell position"
    assert s.broker.get_account().equity == pytest.approx(equity, rel=0.01)
    assert not check_invariants(s, system.cfg.capital)


# ── durable pause / kill and liveness ────────────────────────

def test_kill_survives_restart_until_resumed(system: Checked, feed: PriceFeed) -> None:
    s = system.stack
    s.generators["AAPL"].push(LONG)
    s.cycle(feed)
    system.kill()
    s.cycle(feed)

    s = system.restart()
    status = s.get("/api/v1/status")
    assert status["paused"] and status["risk_halted"], status
    assert "KILL" in (status["pause_reason"] or "")
    s.generators["AAPL"].push(LONG)
    s.cycle(feed)
    system.check()
    assert s.broker.get_positions() == [], "killed engine must not trade after a restart"

    system.resume()
    status = s.get("/api/v1/status")
    assert not status["paused"] and not status["risk_halted"]
    s.generators["AAPL"].push(LONG)
    s.cycle(feed)
    system.check()
    assert s.broker.get_position("AAPL") is not None

    # Resumed state is what the next restart sees.
    s = system.restart()
    assert s.get("/api/v1/status")["paused"] is False


def test_pause_survives_repeated_restarts(system: Checked, feed: PriceFeed) -> None:
    system.pause()
    for _ in range(3):
        s = system.restart()
        s.cycle(feed)
        system.check()
        status = s.get("/api/v1/status")
        assert status["paused"] and not status["risk_halted"]
    system.resume()
    s = system.restart()
    assert s.get("/api/v1/status")["paused"] is False


@pytest.mark.xfail(strict=True, reason=(
    "BUG reported to conductor: each restart wraps the saved pause reason in another "
    "'still paused from before restart: ' prefix, so the phone's reason grows forever."))
def test_pause_reason_does_not_grow_across_restarts(system: Checked, feed: PriceFeed) -> None:
    system.pause()
    for _ in range(3):
        s = system.restart()
    reason = s.get("/api/v1/status")["pause_reason"] or ""
    assert reason.count("before restart") <= 1, reason


def test_healthz_fails_when_the_loop_stalls(system: Checked, feed: PriceFeed,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    import trading_ai.engine.decision_engine as de

    s = system.stack
    s.cycle(feed)
    assert s.client.get("/healthz").status_code == 200
    now = de.time.monotonic()
    monkeypatch.setattr(de.time, "monotonic", lambda: now + s.cfg.heartbeat_max_age + 1)
    r = s.client.get("/healthz")
    assert r.status_code == 503 and r.json()["status"] == "engine loop stalled"
    s.cycle(feed)  # the loop ticks again
    assert s.client.get("/healthz").status_code == 200
