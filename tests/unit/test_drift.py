"""The paper account against the tested engine, day by day."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import insert

from trading_ai.governance import Stage, drift, evaluate, load_policy
from trading_ai.governance.record import FillsRecordSource
from trading_ai.governance.service import breach_reason
from trading_ai.storage import schema as s
from trading_ai.storage.store import TradingStore

from .test_real_money_proof import NOW, sessions, write_record

BOOK = "paper:main"
DAYS = 40


@pytest.fixture
def url(tmp_path: Path) -> str:
    return f"sqlite:///{(tmp_path / 'trading.db').as_posix()}"


def at(day: date, hour: int = 22) -> datetime:
    return datetime.combine(day, time(hour), tzinfo=UTC)


def build(url: str, monkeypatch: pytest.MonkeyPatch, *, stop_copying: int = DAYS,
          mode: str = "paper",
          skip: set[int] = frozenset(), lead: int = 0) -> Any:  # type: ignore[assignment]
    """A record, and a paper account that holds exactly what the test holds until
    day ``stop_copying``, after which it sits in cash."""
    from trading_ai.research.forward.book import replay
    from trading_ai.research.forward.recorder import load_records
    from trading_ai.runtime.calendar import MarketCalendar

    db = write_record(url, monkeypatch, days=DAYS)
    records = load_records(db)
    cash, qty, capital = 1000.0, 0.0, 1000.0
    with db.begin() as conn:
        conn.execute(insert(s.runs).values(
            run_id="r", broker="paper", mode=mode, book=BOOK, symbols="AAPL,MSFT",
            initial_capital=capital, started_at=at(records[0].asof)))
        for i, rec in enumerate(records):
            ahead = min(i + lead, len(records) - 1)
            account = replay(records[: ahead + 1], MarketCalendar()).accounts["champion"]
            close = rec.bars["AAPL"][-1][3]
            target = account.holdings.get("AAPL", 0.0) / account.equity \
                * (cash + qty * close) / close
            if i >= stop_copying:
                target = 0.0
            change = target - qty
            if abs(change) > 1e-9:
                conn.execute(insert(s.fills).values(
                    fill_id=f"f{i}", order_id=f"o{i}", run_id="r", book=BOOK, broker="paper",
                    symbol="AAPL", side="buy" if change > 0 else "sell", quantity=abs(change),
                    price=close, commission=0.0, timestamp=at(rec.asof, 20)))
                cash -= change * close
                qty = target
            if i not in skip:
                conn.execute(insert(s.balance_snapshots).values(
                    run_id="r", book=BOOK, broker="paper", account_id="a", cash=cash,
                    equity=cash + qty * close, timestamp=at(rec.asof)))
    return db


def test_trading_one_day_before_the_test_is_not_drift(
        url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    db = build(url, monkeypatch, lead=1)
    assert not [d for d in drift.compare(db, BOOK) if d.problems]


def since() -> datetime:
    return at(sessions(DAYS)[0])


def test_a_faithful_account_has_no_drift(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    db = build(url, monkeypatch)
    days = drift.compare(db, BOOK)
    assert len(days) == DAYS - 1 and not [d for d in days if d.problems]
    assert drift.check_and_alert(db, lambda *a: pytest.fail("no alert expected")) is None
    record = FillsRecordSource(db, BOOK, lambda _: 1000.0).record("composite", since(), NOW)
    error = record.tracking_error()
    assert error is not None and error < 0.05
    assert evaluate(record, {"max_tracking_error": 0.05})[0].passed


def test_drift_alerts_once_and_fails_the_gate(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    db = build(url, monkeypatch, stop_copying=30)
    sent: list[str] = []
    assert drift.check_and_alert(db, lambda title, message: sent.append(message))
    assert "tested engine holds AAPL" in sent[0]
    assert drift.check_and_alert(db, lambda title, message: sent.append(message)) is None
    assert len(sent) == 1
    record = FillsRecordSource(db, BOOK, lambda _: 1000.0).record("composite", since(), NOW)
    gate = evaluate(record, {"max_tracking_error": 0.05})[0]
    assert not gate.passed and gate.value is None and "drifted" in (gate.note or "")


def test_an_alert_that_was_not_delivered_is_tried_again(
        url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    db = build(url, monkeypatch, stop_copying=30)
    assert drift.check_and_alert(db, lambda *a: False) is None
    assert drift.check_and_alert(db, lambda *a: True)


@pytest.mark.parametrize(("setup", "why"), [
    ({"skip": set(range(5, 15))}, "market days"),      # the engine was off
    ({"skip": set(range(0, DAYS, 2))}, "days needed"),
])
def test_missing_days_fail(url: str, monkeypatch: pytest.MonkeyPatch,
                           setup: dict[str, Any], why: str) -> None:
    db = build(url, monkeypatch, **setup)
    found = drift.tracking(db, BOOK, "composite", since(), NOW)
    assert why in (found.why_not or "")


def test_nothing_to_compare_fails(url: str) -> None:
    db = TradingStore(url).engine
    found = drift.tracking(db, BOOK, "composite", NOW - timedelta(days=60), NOW)
    assert not found.days and "0 of the" in (found.why_not or "")
    assert drift.tracking(db, BOOK, "ma_cross_20_50", since(), NOW).why_not
    assert drift.check_and_alert(db, lambda *a: pytest.fail("nothing to say")) is None


def test_the_engine_loop_never_pays_for_the_comparison(
        url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The paper stage is checked every cycle and has no tracking rule."""
    db = build(url, monkeypatch)
    calls: list[int] = []
    real = drift.compare
    monkeypatch.setattr(drift, "compare", lambda *a: calls.append(1) or real(*a))
    record = FillsRecordSource(db, BOOK, lambda _: 1000.0).record("composite", since(), NOW)
    assert breach_reason(record, load_policy().demotion[Stage.PAPER]) is None and not calls
    record.tracking_error()
    record.tracking_error()
    assert len(calls) == 1 and record.unmatched is None


def test_the_record_is_replayed_once(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from trading_ai.research.forward import book as forward_book

    db = build(url, monkeypatch)
    passes: list[int] = []
    real = forward_book.replay
    monkeypatch.setattr(forward_book, "replay",
                        lambda *a: passes.append(1) or real(*a))
    assert len(drift.compare(db, BOOK)) == DAYS - 1 and len(passes) == 1


def test_a_drifted_live_stage_is_demoted_though_the_gate_has_no_number(
        url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    db = build(url, monkeypatch, stop_copying=30)
    record = FillsRecordSource(db, BOOK, lambda _: 1000.0).record("composite", since(), NOW)
    assert record.tracking_error() is None
    reason = breach_reason(record, load_policy().demotion[Stage.LIVE_SMALL])
    assert reason is not None and "drifted" in reason


def test_a_faithful_live_stage_is_left_alone(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    db = build(url, monkeypatch)
    record = FillsRecordSource(db, BOOK, lambda _: 1000.0).record("composite", since(), NOW)
    assert record.drift_breach(0.10) is None


def test_a_drifting_real_money_account_alerts(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    db = build(url, monkeypatch, stop_copying=30, mode="live")
    sent: list[str] = []
    assert drift.check_and_alert(db, lambda title, message: sent.append(title))
    assert sent == ["Real-money trading has drifted from the test"]
