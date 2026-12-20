"""
End-to-end: one engine per book (lease), crash recovery, activity ids across
restarts, and phone pairing / revocation taking effect without a restart.
"""

from __future__ import annotations

import time

import pytest

from tests.e2e.conftest import Checked
from tests.e2e.harness import CONTROL_TOKEN, PriceFeed, Stack, StackConfig
from trading_ai.core.models import SignalDirection
from trading_ai.runtime.lease import EXIT_LEASE_HELD, LeaseHeldError
from trading_ai.storage import schema as storage_schema

LONG = SignalDirection.LONG


def _fill_count(stack: Stack) -> int:
    with stack.store.engine.connect() as conn:
        return len(conn.execute(storage_schema.fills.select()).all())


def test_second_engine_on_the_same_book_is_refused(system: Checked, feed: PriceFeed) -> None:
    system.stack.cycle(feed)
    with pytest.raises(LeaseHeldError):
        Stack(system.db_url, system.cfg)
    # The running engine is unaffected and keeps its lease.
    system.stack.cycle(feed)
    system.check()
    assert system.stack.lease.held


def test_trading_ai_run_exits_75_while_another_engine_holds_the_book(
        tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    from click.testing import CliRunner

    from trading_ai.main import cli

    db_url = f"sqlite:///{tmp_path / 'run.db'}"
    holder = Stack(db_url, StackConfig(paper_book="main"))
    try:
        monkeypatch.setenv("TRADING_AI_DATABASE_URL", db_url)
        monkeypatch.delenv("TRADING_API_TOKEN", raising=False)

        def no_loop(_seconds: float) -> None:
            raise KeyboardInterrupt
        monkeypatch.setattr(time, "sleep", no_loop)
        result = CliRunner().invoke(cli, ["run", "--symbols", "AAPL", "--paper-book", "main",
                                          "--timeframe", "1d"])
        assert result.exit_code == EXIT_LEASE_HELD, result.output
        assert holder.lease.held
    finally:
        holder.stop()


def test_crashed_engine_frees_the_book_after_the_lease_ttl(make_system, feed: PriceFeed) -> None:  # type: ignore[no-untyped-def]
    system = make_system(StackConfig(lease_ttl=30.0))
    s = system.stack
    s.generators["AAPL"].push(LONG)
    s.cycle(feed)
    s.transfer("deposit", 1_000)
    s.cycle(feed)
    system.check()
    positions = {p.symbol: p.quantity for p in s.broker.get_positions()}
    fills = _fill_count(s)

    s.crash()  # no clean shutdown, lease row left behind
    with pytest.raises(LeaseHeldError):
        Stack(system.db_url, system.cfg)

    # 31 seconds later the stale lease is free and a new engine takes over.
    later = StackConfig(lease_ttl=30.0, lease_clock=lambda: time.time() + 31)
    system.cfg = later
    system.stack = s = Stack(system.db_url, later)
    assert s.lease.held and s.restored and s.startup_report.ok
    assert {p.symbol: p.quantity for p in s.broker.get_positions()} == positions
    s.cycle(feed)
    system.check()
    assert _fill_count(s) == fills, "crash recovery must not duplicate fills"
    assert s.get("/api/v1/funding")["net_deposited"] == pytest.approx(1_000)


def test_activity_ids_continue_across_restarts(system: Checked, feed: PriceFeed) -> None:
    s = system.stack
    s.generators["AAPL"].push(LONG)
    s.cycle(feed)
    system.pause()
    before = s.get("/api/v1/activity", limit=200)
    assert before
    last_id = max(a["id"] for a in before)

    s = system.restart()
    # History survives the restart...
    kept = {a["id"] for a in s.get("/api/v1/activity", limit=200)}
    assert {a["id"] for a in before} <= kept
    # ...and the phone's after_id poll sees only new events, with larger ids.
    system.resume()
    new = s.get("/api/v1/activity", after_id=last_id)
    assert new and all(a["id"] > last_id for a in new)
    assert any(a["kind"] == "resume" for a in new)


def test_paired_phone_works_and_revocation_is_immediate(system: Checked, feed: PriceFeed) -> None:
    s = system.stack
    s.cycle(feed)
    code = s.devices.create_pairing_code("Alfie's phone", "read").code
    r = s.client.post("/api/v1/pair", json={"code": code})
    assert r.status_code == 201, r.text
    paired = r.json()
    token, device_id = paired["token"], paired["device_id"]
    assert paired["scopes"] == ["read"]

    assert s.client.get("/api/v1/account", headers=s.auth(token)).status_code == 200
    # A read-only device can't pause the engine.
    assert s.client.post("/api/v1/control/pause", headers=s.auth(token),
                         json={}).status_code in (401, 403)
    # The code is single use.
    assert s.client.post("/api/v1/pair", json={"code": code}).status_code >= 400

    r = s.client.delete(f"/api/v1/devices/{device_id}", headers=s.auth(CONTROL_TOKEN))
    assert r.status_code == 204, r.text
    # Effective on the very next request, no restart.
    assert s.client.get("/api/v1/account", headers=s.auth(token)).status_code == 401
    assert any(e["action"] == "device.revoke" for e in s.audit.entries(50))

    # And still revoked after a restart.
    s = system.restart()
    assert s.client.get("/api/v1/account", headers=s.auth(token)).status_code == 401
