"""Database invariants used by `trading-ai db check` and the DR drill."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import insert, update

from trading_ai.funding import schema as fs
from trading_ai.funding.store import FundingStore
from trading_ai.observability.dbcheck import check_database
from trading_ai.storage import TradingStore
from trading_ai.storage import schema as s
from trading_ai.storage.events import EventStore


@pytest.fixture
def store(tmp_path: Path) -> Iterator[TradingStore]:
    st = TradingStore(f"sqlite:///{tmp_path / 't.db'}")
    yield st
    st.dispose()


def _order(store: TradingStore, oid: str, client_id: str | None, qty: float = 10,
           filled: float = 10) -> None:
    now = datetime.now(UTC)
    with store.engine.begin() as conn:
        conn.execute(insert(s.orders).values(
            order_id=oid, client_id=client_id, run_id="r1", book="paper:main", broker="paper",
            mode="paper", symbol="AAPL", side="buy", order_type="market", quantity=qty,
            filled_qty=filled,
            status="filled", created_at=now, updated_at=now))


def _fill(store: TradingStore, oid: str, qty: float, fid: str) -> None:
    with store.engine.begin() as conn:
        conn.execute(insert(s.fills).values(
            fill_id=fid, order_id=oid, run_id="r1", book="paper:main", broker="paper", symbol="AAPL",
            side="buy", quantity=qty, price=100.0, commission=0.0,
            timestamp=datetime.now(UTC)))


def _names(report) -> dict[str, bool]:  # type: ignore[no-untyped-def]
    return {c.name: c.ok for c in report.checks}


def test_clean_database_passes(store: TradingStore) -> None:
    FundingStore(store.engine)
    _order(store, "o1", "tai-1")
    _fill(store, "o1", 4, "f1")
    _fill(store, "o1", 6, "f2")
    report = check_database(store.engine)
    assert report.ok, report.to_dict()
    assert set(_names(report)) >= {"schema version", "audit chain", "event chains",
                                   "funding ledger", "order ids", "fills"}
    assert report.counts["orders"] == 1 and report.counts["fills"] == 2
    assert report.newest_record_at is not None


def test_order_and_fill_problems_are_reported(store: TradingStore) -> None:
    _order(store, "o1", None)
    _order(store, "o2", "dup")
    _order(store, "o3", "dup", qty=5, filled=5)
    _fill(store, "o3", 7, "f1")          # more than ordered
    report = check_database(store.engine)
    names = _names(report)
    assert names["order ids"] is False and names["fills"] is False
    detail = {c.name: c.detail for c in report.checks}
    assert "without client_id" in detail["order ids"] and "duplicate" in detail["order ids"]
    assert "o3" in detail["fills"]


def test_unbalanced_ledger_fails(store: TradingStore) -> None:
    FundingStore(store.engine)
    with store.engine.begin() as conn:
        conn.execute(insert(fs.ledger).values(txn_id="t1", account="cash", amount_cents=500,
                                              transfer_id="x", created_at=datetime.now(UTC)))
    assert _names(check_database(store.engine))["funding ledger"] is False


def test_tampered_chains_fail(store: TradingStore) -> None:
    from trading_ai.engine.activity import Activity
    fstore = FundingStore(store.engine)
    fstore.audit("phone", "control.pause", "ok")
    fstore.audit("phone", "control.resume", "ok")
    ev = EventStore(store.engine, "paper:main")
    for i in (1, 2):
        ev.append(Activity(i, datetime.now(UTC), "order", "info", f"m{i}"))
    assert check_database(store.engine).ok
    with store.engine.begin() as conn:
        conn.execute(update(fs.audit_log).where(fs.audit_log.c.action == "control.pause")
                     .values(result="failed"))
    names = _names(check_database(store.engine))
    assert names["audit chain"] is False and names["event chains"] is True


def test_schema_version_mismatch(store: TradingStore) -> None:
    with store.engine.begin() as conn:
        conn.execute(update(s.schema_info).values(value="1"))
    assert _names(check_database(store.engine))["schema version"] is False
