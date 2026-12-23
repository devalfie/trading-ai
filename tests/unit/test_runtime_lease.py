"""Single-instance lease: two engines can't hold the same book."""

from __future__ import annotations

import threading

import pytest
from sqlalchemy import create_engine, update

from trading_ai.runtime.lease import (
    EXIT_LEASE_HELD,
    EngineLease,
    LeaseHeldError,
    LeaseLostError,
    _advisory_key,
    engine_lease,
)


class Clock:
    def __init__(self, t: float = 1_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _owner(lease: EngineLease) -> str:
    holder = lease.holder()
    assert holder is not None
    return str(holder["owner"])


@pytest.fixture
def db(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'lease.db'}")
    yield eng
    eng.dispose()


def test_second_engine_on_same_book_is_refused(db) -> None:
    a = EngineLease(db, "book-1")
    a.acquire()
    b = EngineLease(db, "book-1")
    with pytest.raises(LeaseHeldError) as exc:
        b.acquire()
    assert exc.value.holder["owner"] == a.owner
    assert "already being traded" in str(exc.value)
    assert not b.held
    a.release()
    b.acquire()          # free after release
    assert b.held
    b.release()


def test_different_books_do_not_conflict(db) -> None:
    with EngineLease(db, "a"), EngineLease(db, "b") as b:
        assert b.held


def test_acquire_is_idempotent(db) -> None:
    a = EngineLease(db, "x")
    a.acquire()
    a.acquire()
    assert _owner(a) == a.owner
    a.release()
    assert a.holder() is None
    a.release()          # second release is a no-op


def test_crashed_holder_expires_and_can_be_taken_over(db) -> None:
    clock = Clock()
    dead = EngineLease(db, "x", ttl_seconds=30, clock=clock)
    dead.acquire()       # never renewed, never released: process "crashed"
    clock.t += 10
    with pytest.raises(LeaseHeldError):
        EngineLease(db, "x", ttl_seconds=30, clock=clock).acquire()
    clock.t += 25        # past expiry
    new = EngineLease(db, "x", ttl_seconds=30, clock=clock)
    new.acquire()
    assert _owner(new) == new.owner
    # The old holder finds out on its next renewal.
    with pytest.raises(LeaseLostError):
        dead.renew()
    assert not dead.held
    dead.release()       # must not delete the new holder's row
    assert _owner(new) == new.owner


def test_renew_extends_expiry(db) -> None:
    clock = Clock()
    a = EngineLease(db, "x", ttl_seconds=30, clock=clock)
    a.acquire()
    clock.t += 25
    a.renew()
    clock.t += 25        # 50s after acquire, but only 25s after renewal
    with pytest.raises(LeaseHeldError):
        EngineLease(db, "x", ttl_seconds=30, clock=clock).acquire()


def test_concurrent_starters_only_one_wins(db) -> None:
    results: list[str] = []
    barrier = threading.Barrier(6, timeout=10)
    leases = [EngineLease(db, "race") for _ in range(6)]

    def start(lease: EngineLease) -> None:
        barrier.wait()
        try:
            lease.acquire()
            results.append("won")
        except LeaseHeldError:
            results.append("held")
        except Exception as exc:   # sqlite "database is locked" counts as not winning
            results.append(f"err:{exc}")

    threads = [threading.Thread(target=start, args=(lease,)) for lease in leases]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert results.count("won") == 1


def test_heartbeat_keeps_lease_and_reports_loss(db) -> None:
    # A 2 s lease: a slow CI runner can stall the heartbeat thread for a few hundred ms.
    a = EngineLease(db, "hb", ttl_seconds=2.0)
    a.acquire()
    lost = threading.Event()
    reasons: list[str] = []

    def on_lost(reason: str) -> None:
        reasons.append(reason)
        lost.set()

    a.start_heartbeat(on_lost=on_lost, interval=0.05)
    # Longer than the TTL: only the heartbeat keeps it.
    assert not lost.wait(2.5)
    with pytest.raises(LeaseHeldError):
        EngineLease(db, "hb", ttl_seconds=2.0).acquire()
    # Someone steals the row: the heartbeat notices and calls on_lost.
    with db.begin() as conn:
        conn.execute(update(engine_lease).values(owner="intruder"))
    assert lost.wait(2)
    assert "taken" in reasons[0]
    assert not a.held
    a.release()


def test_bad_ttl_rejected(db) -> None:
    with pytest.raises(ValueError):
        EngineLease(db, "x", ttl_seconds=0)


def test_advisory_key_is_stable_signed_64bit() -> None:
    k = _advisory_key("alpaca:abc")
    assert k == _advisory_key("alpaca:abc")
    assert k != _advisory_key("alpaca:abd")
    assert -(2**63) <= k < 2**63
    assert EXIT_LEASE_HELD == 75
