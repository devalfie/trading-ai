"""Hot standby: a second engine waits on the lease and takes over."""

from __future__ import annotations

import random
import threading
import time

import pytest
from sqlalchemy import create_engine

from trading_ai.runtime.lease import EngineLease, LeaseHeldError
from trading_ai.runtime.standby import Standby, StandbyState


class Clock:
    def __init__(self, t: float = 1_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def db(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'standby.db'}")
    yield eng
    eng.dispose()


def test_free_lease_is_taken_at_once_without_alert(db) -> None:
    alerts: list[str] = []
    sb = Standby(EngineLease(db, "b"), notify=alerts.append)
    assert sb.wait(timeout=1)
    assert sb.lease.held and sb.status.state == StandbyState.ACTIVE
    assert sb.status.polls == 1 and alerts == []
    sb.lease.release()


def test_waits_while_held_and_takes_over_when_heartbeat_stops(db) -> None:
    clock = Clock()
    active = EngineLease(db, "b", ttl_seconds=30, clock=clock)
    active.acquire()
    alerts: list[str] = []
    polls: list[int] = []
    standby_lease = EngineLease(db, "b", ttl_seconds=30, clock=clock)
    sb = Standby(standby_lease, poll_seconds=0.01, jitter=0, notify=alerts.append, clock=clock,
                 on_poll=lambda st: polls.append(st.polls))

    # Active engine keeps renewing: standby stays put.
    stop = threading.Event()
    assert not sb.try_take()
    active.renew()
    clock.t += 20
    active.renew()
    assert not sb.try_take()
    assert sb.status.holder and sb.status.holder["owner"] == active.owner

    # Active engine dies (no more renewals); 31 s later the row has expired.
    clock.t += 31
    assert sb.wait(stop=stop, timeout=5)
    assert standby_lease.held and sb.status.state == StandbyState.ACTIVE
    assert len(alerts) == 1 and "took over b" in alerts[0]
    # The old engine finds out on its next renewal and must stop trading.
    from trading_ai.runtime.lease import LeaseLostError
    with pytest.raises(LeaseLostError):
        active.renew()
    standby_lease.release()


def test_wait_in_a_thread_takes_over_after_release(db) -> None:
    active = EngineLease(db, "b")
    active.acquire()
    sb = Standby(EngineLease(db, "b"), poll_seconds=0.02)
    result: list[bool] = []
    th = threading.Thread(target=lambda: result.append(sb.wait(timeout=5)))
    th.start()
    time.sleep(0.1)
    assert sb.status.state == StandbyState.WAITING and not result
    active.release()          # graceful shutdown of the active engine
    th.join(5)
    assert result == [True] and sb.lease.held
    sb.lease.release()


def test_stop_and_timeout_end_waiting(db) -> None:
    holder = EngineLease(db, "b")
    holder.acquire()
    sb = Standby(EngineLease(db, "b"), poll_seconds=0.01)
    assert not sb.wait(timeout=0.05)
    assert sb.status.state == StandbyState.STOPPED and not sb.lease.held
    stop = threading.Event()
    stop.set()
    assert not sb.wait(stop=stop)
    holder.release()


def test_only_one_of_two_standbys_wins(db) -> None:
    clock = Clock()
    dead = EngineLease(db, "b", ttl_seconds=30, clock=clock)
    dead.acquire()
    clock.t += 31
    a = Standby(EngineLease(db, "b", ttl_seconds=30, clock=clock), clock=clock)
    b = Standby(EngineLease(db, "b", ttl_seconds=30, clock=clock), clock=clock)
    assert a.try_take()
    assert not b.try_take()
    with pytest.raises(LeaseHeldError):
        b.lease.acquire()
    a.lease.release()


def test_database_errors_keep_waiting(db) -> None:
    lease = EngineLease(db, "b")
    calls = {"n": 0}
    real = lease.acquire

    def flaky() -> None:
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("database is locked")
        real()

    lease.acquire = flaky  # type: ignore[method-assign]
    sb = Standby(lease, poll_seconds=0.01, rng=random.Random(1))
    assert sb.wait(timeout=5)
    assert sb.status.errors == 2 and "locked" in (sb.status.last_error or "")
    assert sb.status.as_dict()["state"] == "active"
    lease.release()


def test_failing_alert_does_not_block_takeover(db) -> None:
    clock = Clock()
    EngineLease(db, "b", ttl_seconds=30, clock=clock).acquire()
    sb = Standby(EngineLease(db, "b", ttl_seconds=30, clock=clock), poll_seconds=0.01,
                 clock=clock, notify=lambda m: (_ for _ in ()).throw(RuntimeError("ntfy down")))
    assert not sb.try_take()
    clock.t += 31
    assert sb.wait(timeout=5)
    sb.lease.release()


def test_bad_arguments(db) -> None:
    with pytest.raises(ValueError):
        Standby(EngineLease(db, "b"), poll_seconds=0)
    with pytest.raises(ValueError):
        Standby(EngineLease(db, "b"), jitter=2)


def test_run_standby_refuses_a_throwaway_paper_book() -> None:
    from click.testing import CliRunner

    from trading_ai.main import cli
    res = CliRunner().invoke(cli, ["run", "--broker", "paper", "--standby", "--no-db"])
    assert "--standby needs a database" in res.output
