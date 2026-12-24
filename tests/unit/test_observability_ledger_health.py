"""The daily health message must not call a stopped appliance healthy."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine

from trading_ai.observability import ledger_health
from trading_ai.runtime import health
from trading_ai.storage.audit import AuditLog
from trading_ai.storage.engine_state import EngineStateStore
from trading_ai.storage.store import TradingStore

NOW = datetime(2026, 12, 21, 12, tzinfo=UTC)        # a Monday


@pytest.fixture
def url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.delenv("TRADING_AI_DATA_PROVIDER", raising=False)
    return f"sqlite:///{tmp_path / 'trading.db'}"


def _run(url: str, book: str = "main", started: datetime = NOW) -> None:
    store = TradingStore(url)
    with store.engine.begin() as conn:
        from trading_ai.storage.schema import runs

        conn.execute(runs.insert().values(run_id=f"{book}-{started.day}", broker="paper",
                                          mode="paper", book=book, symbols="AAPL",
                                          started_at=started))


def _record(url: str, asof: str) -> None:
    AuditLog(create_engine(url)).record("engine", "forward.day", target=asof)


def _status(url: str, name: str, now: datetime = NOW) -> health.Check:
    return next(c for c in ledger_health.checks(url, now) if c.name == name)


@pytest.mark.parametrize("paused,halted,word", [(True, False, "paused"), (True, True, "halted")])
def test_stopped_trading_warns(url: str, paused: bool, halted: bool, word: str) -> None:
    _run(url)
    EngineStateStore(create_engine(url), "main").save(paused, halted, "circuit breaker: -3%")
    check = _status(url, "trading")
    assert check.status == health.WARN
    assert word in check.detail and "circuit breaker" in check.detail


def test_resumed_trading_and_an_old_books_pause_are_fine(url: str) -> None:
    _run(url, "old", datetime(2026, 12, 1, tzinfo=UTC))
    _run(url, "main")
    EngineStateStore(create_engine(url), "old").save(True, False, "manual")
    assert _status(url, "trading").status == health.OK


@pytest.mark.parametrize("asof,status", [("2026-12-18", "ok"), ("2026-12-16", "ok"),
                                         ("2026-12-15", "warn")])
def test_forward_record_that_stopped_warns(url: str, asof: str, status: str) -> None:
    _run(url)
    _record(url, asof)
    assert _status(url, "forward record").status == status


def test_forward_record_that_never_started_warns(url: str) -> None:
    _run(url, started=datetime(2026, 12, 1, tzinfo=UTC))
    assert _status(url, "forward record").status == health.WARN


def test_new_install_and_invented_prices_do_not_warn(url: str,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    _run(url)
    assert _status(url, "forward record").status == health.OK
    monkeypatch.setenv("TRADING_AI_DATA_PROVIDER", "synthetic")
    _run(url, "other", datetime(2026, 12, 1, tzinfo=UTC))
    assert _status(url, "forward record").status == health.UNKNOWN


def test_no_database_is_unknown_and_not_created(url: str) -> None:
    assert {c.status for c in ledger_health.checks(url, NOW)} == {health.UNKNOWN}
    assert health.sqlite_path(url) is not None and not health.sqlite_path(url).exists()


def test_health_report_includes_them(url: str, tmp_path: Path) -> None:
    _run(url)

    def no_clock(server: str) -> float:
        raise OSError

    report = health.collect(url, tmp_path, offset=no_clock)
    assert {"trading", "forward record"} <= {c.name for c in report.checks}
