"""Schema v6: funding transfers and ledger scoped by book (funding/books.py)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import insert, inspect, text

from trading_ai.brokers.paper import PaperBroker
from trading_ai.funding import (
    FundingError,
    FundingLimits,
    FundingService,
    FundingStore,
    ManualProvider,
    SimulatedProvider,
    TransferStatus,
)
from trading_ai.funding import schema as fs
from trading_ai.funding.books import BACKFILL_ENV, FundingBookError
from trading_ai.storage import TradingStore
from trading_ai.storage import schema as s

T0 = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def db(tmp_path):
    st = TradingStore(f"sqlite:///{tmp_path / 'f.db'}")
    yield st
    st.dispose()


def _svc(engine, book, clock, provider=None, cash=50_000.0):  # noqa: ANN001
    broker = PaperBroker(initial_capital=cash)
    broker.connect()
    return FundingService(FundingStore(engine, book=book), provider or SimulatedProvider(broker),
                          available_cash=lambda: broker.get_account().cash,
                          limits=FundingLimits(cooling_off_hours=0), clock=clock)


def _deposit(svc, bank_id, amount, key):  # noqa: ANN001
    t, ch = svc.request("deposit", amount, bank_id, key, actor="test")
    return svc.confirm(t.transfer_id, ch, amount, actor="test")


# ── isolation between books ─────────────────────────────────

def test_two_books_do_not_see_each_other(db) -> None:
    clock = Clock()
    a = _svc(db.engine, "alpaca:A", clock)
    b = _svc(db.engine, "paper:B", clock)
    bank = a.add_bank_account("Main", "1234")     # bank accounts are shared

    ta = _deposit(a, bank.account_id, "100.00", "key-a-000001")
    tb = _deposit(b, bank.account_id, "7.50", "key-b-000001")
    assert ta.status == tb.status == TransferStatus.SETTLED
    assert ta.book == "alpaca:A" and tb.book == "paper:B"

    assert [t.transfer_id for t in a.store.list_transfers()] == [ta.transfer_id]
    assert [t.transfer_id for t in b.store.list_transfers()] == [tb.transfer_id]
    assert a.summary()["net_deposited"] == 100.0
    assert b.summary()["net_deposited"] == 7.5
    assert [f.amount for f in a.flows()] == [100.0]
    assert [f.amount for f in b.flows()] == [7.5]
    for svc in (a, b):   # each book's ledger balances on its own
        assert sum(svc.store.balances().values()) == 0

    # one book can't read or act on the other's transfer
    assert a.store.get_transfer(tb.transfer_id) is None
    assert a.store.ledger_entries(tb.transfer_id) == []
    with pytest.raises(FundingError) as e:
        a.mark_settled(tb.transfer_id)
    assert e.value.code == "unknown_transfer"

    # the unscoped admin view (funding CLI) sees both
    admin = FundingStore(db.engine)
    assert len(admin.list_transfers()) == 2
    assert admin.balances()["cash"] == 10_750


def test_idempotency_key_reused_in_other_book_is_a_conflict(db) -> None:
    clock = Clock()
    a = _svc(db.engine, "alpaca:A", clock)
    b = _svc(db.engine, "paper:B", clock)
    bank = a.add_bank_account("Main", "1234")
    a.request("deposit", "5", bank.account_id, "same-key-0001", actor="test")
    with pytest.raises(FundingError) as e:
        b.request("deposit", "5", bank.account_id, "same-key-0001", actor="test")
    assert e.value.code == "idempotency_conflict"


def test_pending_and_daily_limits_are_per_book(db) -> None:
    clock = Clock()
    a = _svc(db.engine, "alpaca:A", clock)
    a.limits = FundingLimits(cooling_off_hours=0, max_pending=1)
    b = _svc(db.engine, "paper:B", clock)
    b.limits = FundingLimits(cooling_off_hours=0, max_pending=1)
    bank = a.add_bank_account("Main", "1234")
    a.request("deposit", "5", bank.account_id, "pend-a-00001", actor="test")
    b.request("deposit", "5", bank.account_id, "pend-b-00001", actor="test")  # not blocked by A


def test_unscoped_cli_settle_posts_to_the_transfers_book(db) -> None:
    clock = Clock()
    a = _svc(db.engine, "alpaca:A", clock, provider=ManualProvider())
    bank = a.add_bank_account("Main", "1234")
    t, ch = a.request("deposit", "20", bank.account_id, "manual-0001", actor="test")
    a.confirm(t.transfer_id, ch, "20", actor="test")
    cli = FundingService(FundingStore(db.engine), ManualProvider(), available_cash=lambda: 0.0)
    cli.mark_settled(t.transfer_id)
    assert {e["book"] for e in FundingStore(db.engine).ledger_entries(t.transfer_id)} == {"alpaca:A"}
    assert a.summary()["net_deposited"] == 20.0


def test_audit_detail_names_the_book(db) -> None:
    clock = Clock()
    a = _svc(db.engine, "alpaca:A", clock)
    a.add_bank_account("Main", "1234")
    assert a.store.audit_entries(1)[0]["detail"]["book"] == "alpaca:A"


# ── migration v6 ────────────────────────────────────────────

def _as_v5(st: TradingStore, runs: list[str], transfers: int = 1) -> None:
    """Turn a fresh database into a v5 one with funding rows and no book columns."""
    FundingStore(st.engine)                     # create funding tables
    now = T0
    with st.engine.begin() as conn:
        for i, book in enumerate(runs):
            conn.execute(insert(s.runs).values(
                run_id=f"r{i}", book=book, broker="paper", mode="paper",
                started_at=now, symbols="SPY", initial_capital=1000.0))
        for i in range(transfers):
            tid = f"tr_{i}"
            conn.execute(insert(fs.transfers).values(
                transfer_id=tid, direction="deposit", amount_cents=100, currency="USD",
                bank_account_id="ba", status="settled", idempotency_key=f"k{i}",
                confirm_attempts=0, provider="simulated", requested_via="t",
                created_at=now, updated_at=now))
            conn.execute(insert(fs.ledger), [
                {"txn_id": f"{tid}:s", "account": "cash", "amount_cents": 100,
                 "transfer_id": tid, "memo": "", "created_at": now},
                {"txn_id": f"{tid}:s", "account": "bank:ba", "amount_cents": -100,
                 "transfer_id": tid, "memo": "", "created_at": now}])
        for table in ("funding_transfers", "funding_ledger"):
            conn.execute(text(f"DROP INDEX IF EXISTS ix_{table}_book"))
            conn.execute(text(f"ALTER TABLE {table} DROP COLUMN book"))
        conn.execute(s.schema_info.update().values(value="5"))
    st.dispose()


def _books(st: TradingStore, table: str) -> set[str | None]:
    with st.engine.connect() as conn:
        return {r[0] for r in conn.execute(text(f"SELECT book FROM {table}"))}


def test_v6_backfills_the_single_funded_book(tmp_path) -> None:
    url = f"sqlite:///{tmp_path / 'old.db'}"
    _as_v5(TradingStore(url), runs=["alpaca:ACC", "run:abc", "run:def"])
    st = TradingStore(url)
    assert "book" in {c["name"] for c in inspect(st.engine).get_columns("funding_transfers")}
    assert _books(st, "funding_transfers") == {"alpaca:ACC"}
    assert _books(st, "funding_ledger") == {"alpaca:ACC"}
    with st.engine.connect() as conn:
        assert conn.execute(s.schema_info.select()).mappings().one()["value"] == str(s.SCHEMA_VERSION)
    st.dispose()


def test_v6_refuses_to_guess_between_books(tmp_path, monkeypatch) -> None:
    url = f"sqlite:///{tmp_path / 'old.db'}"
    _as_v5(TradingStore(url), runs=["alpaca:ACC", "paper:mine"])
    monkeypatch.delenv(BACKFILL_ENV, raising=False)
    with pytest.raises(FundingBookError, match="paper:mine"):
        TradingStore(url)
    monkeypatch.setenv(BACKFILL_ENV, "paper:mine")
    st = TradingStore(url)
    assert _books(st, "funding_transfers") == {"paper:mine"}
    st.dispose()


def test_v6_without_runs_leaves_rows_for_the_first_book_to_adopt(tmp_path) -> None:
    url = f"sqlite:///{tmp_path / 'old.db'}"
    _as_v5(TradingStore(url), runs=[])
    st = TradingStore(url)
    assert _books(st, "funding_transfers") == {None}
    store = FundingStore(st.engine, book="alpaca:NEW")
    assert len(store.list_transfers()) == 1
    assert _books(st, "funding_ledger") == {"alpaca:NEW"}
    st.dispose()


def test_adoption_refused_when_another_book_exists(db) -> None:
    clock = Clock()
    a = _svc(db.engine, "alpaca:A", clock)
    bank = a.add_bank_account("Main", "1234")
    _deposit(a, bank.account_id, "1", "adopt-a-0001")
    legacy = FundingService(FundingStore(db.engine), SimulatedProvider(PaperBroker()),
                            available_cash=lambda: 0.0, clock=clock,
                            limits=FundingLimits(cooling_off_hours=0))
    legacy.request("deposit", "2", bank.account_id, "unscoped-0001", actor="test")
    b = FundingStore(db.engine, book="paper:B")   # must not swallow the unscoped row
    assert b.list_transfers() == []
    assert len(FundingStore(db.engine).list_transfers()) == 2


def test_matcher_baseline_is_per_book_and_keeps_legacy(db) -> None:
    from trading_ai.funding.matcher import ActivityMatcher, StaticCashActivities, matcher_state
    clock = Clock()
    a = _svc(db.engine, "alpaca:A", clock, provider=ManualProvider())
    ActivityMatcher(a, StaticCashActivities())     # creates the matcher tables
    with db.engine.begin() as conn:
        conn.execute(matcher_state.insert().values(key="baseline", value="2026-01-02"))
    assert ActivityMatcher(a, StaticCashActivities()).baseline.isoformat() == "2026-01-02"
    clock.now = T0 + timedelta(days=30)
    b = _svc(db.engine, "alpaca:B", clock, provider=ManualProvider())
    m = ActivityMatcher(b, StaticCashActivities())
    assert m.baseline.isoformat() == "2026-01-02"   # legacy row copied, then its own
    with db.engine.connect() as conn:
        keys = {r[0] for r in conn.execute(text("SELECT key FROM funding_matcher_state"))}
    assert {"baseline", "baseline:alpaca:A", "baseline:alpaca:B"} <= keys
