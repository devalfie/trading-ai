"""Multi-account view: books side by side, consolidated totals and history."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from trading_ai.analytics import performance as perf
from trading_ai.api.accounts import AccountsApi, ConsolidatedHistory, accounts_router
from trading_ai.api.history import HistorySource
from trading_ai.brokers.paper import PaperBroker
from trading_ai.funding import FundingLimits, FundingService, FundingStore, SimulatedProvider
from trading_ai.storage import TradingStore
from trading_ai.storage.accounts import (
    CONSOLIDATED,
    AccountsReader,
    UnknownBookError,
    default_label,
)

T0 = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)


@pytest.fixture
def store(tmp_path):
    st = TradingStore(f"sqlite:///{tmp_path / 'a.db'}")
    yield st
    st.dispose()


def _run(store, book, mode, broker="alpaca", run_id=None, at=T0):  # noqa: ANN001
    store.start_run(run_id or f"r-{book}-{at.timestamp()}", broker, mode, book)


def _bal(store, book, ts, equity, cash=None, broker="alpaca", currency="USD"):  # noqa: ANN001
    store.record_balance(run_id="r", book=book, broker=broker, cash=equity if cash is None else cash,
                         equity=equity, timestamp=ts, currency=currency)


def _reader(store, now=T0 + timedelta(days=3), **kw):  # noqa: ANN001
    return AccountsReader(store, clock=lambda: now.timestamp(), **kw)


def _two_books(store) -> None:  # noqa: ANN001
    _run(store, "alpaca:PAPER1", "paper")
    _run(store, "alpaca:LIVE1", "live")
    for d in range(3):
        _bal(store, "alpaca:PAPER1", T0 + timedelta(days=d), 100_000 + 1_000 * d)
    # live account starts a day later and snapshots at different times
    _bal(store, "alpaca:LIVE1", T0 + timedelta(days=1, hours=1), 5_000, cash=4_000)
    _bal(store, "alpaca:LIVE1", T0 + timedelta(days=2, hours=1), 5_100, cash=4_000)


def test_books_lists_each_account_with_latest_balance(store) -> None:
    _two_books(store)
    _run(store, "run:abc123", "paper", broker="paper")          # throwaway run: hidden
    _bal(store, "run:abc123", T0, 1.0, broker="paper")
    store.replace_positions("alpaca:LIVE1", "alpaca", [dict(
        symbol="AAPL", side="long", quantity=1, avg_entry_price=100.0)])

    books = {b.book: b for b in _reader(store).books()}
    assert set(books) == {"alpaca:LIVE1", "alpaca:PAPER1"}
    live, paper = books["alpaca:LIVE1"], books["alpaca:PAPER1"]
    assert (live.mode, live.equity, live.cash, live.open_positions) == ("live", 5_100, 4_000, 1)
    assert (paper.mode, paper.equity, paper.open_positions) == ("paper", 102_000, 0)
    assert live.label == "Alpaca live" and paper.label == "Alpaca paper"
    assert live.running and live.stale           # "now" is a day after the last snapshot
    assert "run:abc123" in [b.book for b in _reader(store, include_runs=True).books()]
    assert "run:abc123" in _reader(store).book_names(also=["run:abc123"])


def test_stale_flag_and_labels(store) -> None:
    _run(store, "paper:main", "paper", broker="paper")
    _bal(store, "paper:main", T0, 10_000, broker="paper")
    fresh = _reader(store, now=T0 + timedelta(minutes=5), labels={"paper:main": "Sandbox"})
    [b] = fresh.books()
    assert b.label == "Sandbox" and not b.stale
    [b] = _reader(store, now=T0 + timedelta(hours=1)).books()
    assert b.stale and b.label == "Paper (main)"
    assert default_label("run:0123456789", "paper", "paper") == "Paper run 01234567"


def test_consolidated_totals_per_currency(store) -> None:
    _two_books(store)
    _run(store, "ibkr:GBP1", "live", broker="ibkr")
    _bal(store, "ibkr:GBP1", T0, 2_000, broker="ibkr", currency="GBP")
    out = {c["currency"]: c for c in _reader(store).consolidated()}
    assert out["USD"]["equity"] == 107_100
    assert out["USD"]["cash"] == 106_000
    assert sorted(out["USD"]["books"]) == ["alpaca:LIVE1", "alpaca:PAPER1"]
    assert out["USD"]["updated_at"] == T0 + timedelta(days=2)     # stalest part
    assert out["GBP"]["equity"] == 2_000                          # never summed with USD


def test_consolidated_curve_forward_fills_each_book(store) -> None:
    _two_books(store)
    curve = _reader(store).consolidated_balances()
    eq = [(p["timestamp"], p["equity"], p["books"]) for p in curve]
    assert eq == [
        (T0, 100_000, 1),
        (T0 + timedelta(days=1), 101_000, 1),
        (T0 + timedelta(days=1, hours=1), 106_000, 2),
        (T0 + timedelta(days=2), 107_000, 2),               # live carried forward at 5,000
        (T0 + timedelta(days=2, hours=1), 107_100, 2),
    ]


def test_consolidated_curve_seeds_from_before_since(store) -> None:
    _two_books(store)
    since = T0 + timedelta(days=1, hours=12)
    curve = _reader(store).consolidated_balances(since)
    assert curve[0]["timestamp"] == since
    assert curve[0]["equity"] == 106_000 and curve[0]["books"] == 2
    assert curve[-1]["equity"] == 107_100


def test_new_book_joining_is_a_flow_not_profit(store) -> None:
    _two_books(store)
    r = _reader(store)
    flows = r.consolidated_flows()
    assert [(f.timestamp, f.amount) for f in flows] == [(T0 + timedelta(days=1, hours=1), 5_000)]
    days = perf.daily_pnl(r.consolidated_balances(), [], flows)
    by_day = {d["date"]: d["pnl"] for d in days}
    # day 2: paper +1,000, live joined at 5,000 (flow) → +1,000 profit, not +6,000
    assert by_day[(T0 + timedelta(days=1)).date().isoformat()] == pytest.approx(1_000)
    assert by_day[(T0 + timedelta(days=2)).date().isoformat()] == pytest.approx(1_100)


def test_consolidated_curve_uses_one_currency(store) -> None:
    _two_books(store)
    _run(store, "ibkr:GBP1", "live", broker="ibkr")
    _bal(store, "ibkr:GBP1", T0, 2_000, broker="ibkr", currency="GBP")
    r = _reader(store)
    assert r.consolidated_balances()[-1]["equity"] == 107_100          # majority currency
    assert r.consolidated_balances(currency="GBP")[-1]["equity"] == 2_000


def test_resolve_book(store) -> None:
    _two_books(store)
    r = _reader(store)
    assert r.resolve(None, "alpaca:LIVE1") == "alpaca:LIVE1"
    assert r.resolve("", "alpaca:LIVE1") == "alpaca:LIVE1"
    assert r.resolve("all", "alpaca:LIVE1") == CONSOLIDATED
    assert r.resolve("alpaca:PAPER1", "alpaca:LIVE1") == "alpaca:PAPER1"
    assert r.resolve("run:own", "run:own") == "run:own"                # own hidden book
    with pytest.raises(UnknownBookError):
        r.resolve("alpaca:TYPO", "alpaca:LIVE1")


def test_book_flows_match_funding_service(store) -> None:
    _two_books(store)
    broker = PaperBroker(initial_capital=10_000)
    broker.connect()
    svc = FundingService(FundingStore(store.engine, book="alpaca:LIVE1"), SimulatedProvider(broker),
                         available_cash=lambda: broker.get_account().cash,
                         limits=FundingLimits(cooling_off_hours=0))
    bank = svc.add_bank_account("Main", "1234")
    t, ch = svc.request("deposit", "250.00", bank.account_id, "key-acc-000001", actor="t")
    svc.confirm(t.transfer_id, ch, "250.00", actor="t")
    t, ch = svc.request("withdrawal", "40.00", bank.account_id, "key-acc-000002", actor="t")
    svc.confirm(t.transfer_id, ch, "40.00", actor="t")

    r = _reader(store, funding_engine=store.engine)
    mine = sorted((f.timestamp, f.amount) for f in r.book_flows("alpaca:LIVE1"))
    assert mine == sorted((f.timestamp, f.amount) for f in svc.flows())
    assert r.book_flows("alpaca:PAPER1") == []
    assert sorted(f.amount for f in r.consolidated_flows()) == [-40.0, 250.0, 5_000.0]
    assert _reader(store).book_flows("alpaca:LIVE1") == []             # funding not set up


# ── API ──────────────────────────────────────────────────────

def _client(store, default_book="alpaca:LIVE1"):  # noqa: ANN001
    api = AccountsApi(_reader(store), HistorySource(store, book=default_book))
    app = FastAPI()
    app.include_router(accounts_router(api))
    return api, TestClient(app)


def test_accounts_endpoint(store) -> None:
    _two_books(store)
    _, client = _client(store)
    body = client.get("/api/v1/accounts").json()
    assert body["default_book"] == "alpaca:LIVE1"
    books = {b["book"]: b for b in body["books"]}
    assert books["alpaca:LIVE1"]["is_default"] and not books["alpaca:PAPER1"]["is_default"]
    assert books["alpaca:LIVE1"]["updated_at"].endswith("+00:00")
    [usd] = body["consolidated"]
    assert usd["equity"] == 107_100


def test_accounts_endpoint_lists_own_run_book_but_keeps_it_out_of_totals(store) -> None:
    _two_books(store)
    _run(store, "run:own", "paper", broker="paper")
    _bal(store, "run:own", T0, 1_000_000, broker="paper")
    _, client = _client(store, default_book="run:own")
    body = client.get("/api/v1/accounts").json()
    assert "run:own" in [b["book"] for b in body["books"]]
    assert body["consolidated"][0]["equity"] == 107_100


def test_accounts_api_history_and_positions(store) -> None:
    _two_books(store)
    store.replace_positions("alpaca:PAPER1", "alpaca", [dict(
        symbol="MSFT", side="long", quantity=2, avg_entry_price=300.0)])
    api, _ = _client(store)
    assert api.history(None) is api.default
    assert api.history("alpaca:LIVE1") is api.default and api.is_own("alpaca:LIVE1")
    assert isinstance(api.history("all"), ConsolidatedHistory)
    other = api.history("alpaca:PAPER1")
    assert other.book == "alpaca:PAPER1" and not api.is_own("alpaca:PAPER1")
    assert other.balances()[-1]["equity"] == 102_000
    assert [p["symbol"] for p in api.positions("alpaca:PAPER1")] == ["MSFT"]
    assert [p["symbol"] for p in api.positions("all")] == ["MSFT"]
    assert api.trade_source("all").list_trades() == []
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        api.history("nope")
    assert exc.value.status_code == 404
