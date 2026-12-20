"""Auto-settling manual transfers from the broker's cash history (phase 2, W7)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from sqlalchemy import create_engine, inspect, text

from trading_ai.funding import FundingService, FundingStore, ManualProvider, TransferStatus
from trading_ai.funding.matcher import (
    ActivityMatcher,
    AlpacaCashActivities,
    CashActivity,
    MatcherSettings,
    StaticCashActivities,
    _v5_transfer_match,
    add_business_days,
    parse_alpaca_activity,
)
from trading_ai.funding.models import Direction, FundingLimits
from trading_ai.notify.base import MemoryNotifier
from trading_ai.storage import TradingStore

# Monday 2026-12-21, noon UTC
T0 = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: float) -> None:
        self.now += timedelta(**kw)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def db(tmp_path):  # type: ignore[no-untyped-def]
    st = TradingStore(f"sqlite:///{tmp_path / 'm.db'}")
    yield st
    st.dispose()


@pytest.fixture
def flows() -> list[float]:
    return []


@pytest.fixture
def svc(db, clock, flows) -> FundingService:  # type: ignore[no-untyped-def]
    s = FundingService(FundingStore(db.engine), ManualProvider(), available_cash=lambda: 50_000.0,
                       limits=FundingLimits(max_pending=10), clock=clock,
                       on_flow=lambda amt, t: flows.append(amt))
    s.add_bank_account("Main", "1234")
    clock.advance(hours=49)  # past cooling-off: Wednesday 13:00
    return s


@pytest.fixture
def source() -> StaticCashActivities:
    return StaticCashActivities()


@pytest.fixture
def notifier() -> MemoryNotifier:
    return MemoryNotifier()


@pytest.fixture
def matcher(svc, source, notifier, clock) -> ActivityMatcher:  # type: ignore[no-untyped-def]
    m = ActivityMatcher(svc, source, notifier=notifier, clock=clock)
    m.baseline  # first run today: Wednesday 2026-12-23  # noqa: B018
    return m


def _submit(svc: FundingService, direction: str, amount: str, key: str) -> str:
    bank = svc.store.list_bank_accounts()[0].account_id
    t, challenge = svc.request(direction, amount, bank, key, actor="phone-funding")
    return svc.confirm(t.transfer_id, challenge, amount, actor="phone-funding").transfer_id


def _act(aid: str, on: date, direction: Direction, cents: int, status: str = "executed"
         ) -> CashActivity:
    return CashActivity(aid, on, direction, cents, status)


def _ledger_sums_to_zero(svc: FundingService) -> None:
    assert sum(svc.store.balances().values()) == 0


TODAY = date(2026, 12, 23)


# ── matching ─────────────────────────────────────────────────

def test_exact_match_settles_automatically(svc, source, matcher, notifier, flows) -> None:  # type: ignore[no-untyped-def]
    tid = _submit(svc, "deposit", "500.00", "dep-key-0001")
    source.add(_act("a1", TODAY + timedelta(days=1), Direction.DEPOSIT, 50_000))
    report = matcher.run_once()
    assert report.matched == [(tid, "a1")]
    t = svc.store.get_transfer(tid)
    assert t.status == TransferStatus.SETTLED
    assert (t.settled_by, t.matched_activity_id) == ("auto", "a1")
    assert flows == [500.0]
    _ledger_sums_to_zero(svc)
    settle = [e for e in svc.store.audit_entries(action_prefix="funding.settle")]
    assert settle[0]["detail"]["settled_by"] == "auto"
    assert len(notifier.alerts) == 1
    # Running again changes nothing.
    assert not matcher.run_once().changed


def test_withdrawal_matches_negative_activity(svc, source, matcher) -> None:  # type: ignore[no-untyped-def]
    tid = _submit(svc, "withdrawal", "200.00", "wd-key-0001")
    source.add(parse_alpaca_activity({"id": "20261224::x", "activity_type": "CSW",
                                      "date": "2026-12-24", "net_amount": "-200",
                                      "status": "executed"}))
    assert matcher.run_once().matched == [(tid, "20261224::x")]
    _ledger_sums_to_zero(svc)


def test_two_equal_deposits_are_not_guessed(svc, source, matcher, notifier) -> None:  # type: ignore[no-untyped-def]
    a = _submit(svc, "deposit", "100.00", "dep-key-000a")
    b = _submit(svc, "deposit", "100.00", "dep-key-000b")
    source.add(_act("x1", TODAY, Direction.DEPOSIT, 10_000))
    report = matcher.run_once()
    assert report.matched == [] and report.flagged == ["x1"]
    assert svc.store.get_transfer(a).status == TransferStatus.SUBMITTED
    assert svc.store.get_transfer(b).status == TransferStatus.SUBMITTED
    assert len(notifier.alerts) == 1
    matcher.run_once()
    assert len(notifier.alerts) == 1  # flagged once only


def test_one_transfer_two_activities_not_guessed(svc, source, matcher) -> None:  # type: ignore[no-untyped-def]
    tid = _submit(svc, "deposit", "100.00", "dep-key-0001")
    source.add(_act("x1", TODAY, Direction.DEPOSIT, 10_000))
    source.add(_act("x2", TODAY + timedelta(days=1), Direction.DEPOSIT, 10_000))
    report = matcher.run_once()
    assert report.matched == [] and sorted(report.flagged) == ["x1", "x2"]
    assert svc.store.get_transfer(tid).status == TransferStatus.SUBMITTED


def test_ambiguity_resolves_after_manual_settle(svc, source, matcher) -> None:  # type: ignore[no-untyped-def]
    a = _submit(svc, "deposit", "100.00", "dep-key-000a")
    b = _submit(svc, "deposit", "100.00", "dep-key-000b")
    source.add(_act("x1", TODAY, Direction.DEPOSIT, 10_000))
    matcher.run_once()
    svc.mark_settled(a)  # the owner settles one by hand
    assert svc.store.get_transfer(a).settled_by == "manual"
    assert matcher.run_once().matched == [(b, "x1")]


def test_amount_mismatch_does_not_settle(svc, source, matcher) -> None:  # type: ignore[no-untyped-def]
    tid = _submit(svc, "deposit", "100.00", "dep-key-0001")
    source.add(_act("x1", TODAY, Direction.DEPOSIT, 10_001))
    assert matcher.run_once().matched == []
    assert svc.store.get_transfer(tid).status == TransferStatus.SUBMITTED


def test_direction_mismatch_does_not_settle(svc, source, matcher) -> None:  # type: ignore[no-untyped-def]
    tid = _submit(svc, "deposit", "100.00", "dep-key-0001")
    source.add(_act("x1", TODAY, Direction.WITHDRAWAL, 10_000))
    assert matcher.run_once().matched == []
    assert svc.store.get_transfer(tid).status == TransferStatus.SUBMITTED


def test_out_of_window_does_not_settle(svc, source, matcher) -> None:  # type: ignore[no-untyped-def]
    tid = _submit(svc, "deposit", "100.00", "dep-key-0001")  # Wednesday 23rd
    # 5 business days after Wed 23rd = Wed 30th; Thursday 31st is outside.
    source.add(_act("late", date(2026, 12, 31), Direction.DEPOSIT, 10_000))
    source.add(_act("early", TODAY - timedelta(days=2), Direction.DEPOSIT, 10_000))
    assert matcher.run_once().matched == []
    assert svc.store.get_transfer(tid).status == TransferStatus.SUBMITTED


def test_window_edges(svc, source, matcher) -> None:  # type: ignore[no-untyped-def]
    a = _submit(svc, "deposit", "100.00", "dep-key-000a")
    b = _submit(svc, "deposit", "200.00", "dep-key-000b")
    source.add(_act("edge-late", date(2026, 12, 30), Direction.DEPOSIT, 10_000))
    source.add(_act("edge-early", TODAY - timedelta(days=1), Direction.DEPOSIT, 20_000))
    assert set(matcher.run_once().matched) == {(a, "edge-late"), (b, "edge-early")}


def test_canceled_activity_ignored(svc, source, matcher) -> None:  # type: ignore[no-untyped-def]
    tid = _submit(svc, "deposit", "100.00", "dep-key-0001")
    source.add(_act("x1", TODAY, Direction.DEPOSIT, 10_000, status="canceled"))
    assert matcher.run_once().matched == []
    assert svc.store.get_transfer(tid).status == TransferStatus.SUBMITTED


def test_only_manual_transfers_are_matched(db, clock, source) -> None:  # type: ignore[no-untyped-def]
    from trading_ai.brokers.paper import PaperBroker
    from trading_ai.funding import SimulatedProvider

    class Stuck(SimulatedProvider):
        def submit(self, transfer, bank):  # type: ignore[no-untyped-def]
            from trading_ai.funding.providers import ProviderResult, ProviderState
            return ProviderResult(ProviderState.PENDING, "sim")

        def poll(self, transfer):  # type: ignore[no-untyped-def]
            from trading_ai.funding.providers import ProviderResult, ProviderState
            return ProviderResult(ProviderState.PENDING, "sim")

    broker = PaperBroker(initial_capital=1000.0)
    broker.connect()
    s = FundingService(FundingStore(db.engine), Stuck(broker), available_cash=lambda: 1000.0,
                       clock=clock)
    s.add_bank_account("Main", "1234")
    clock.advance(hours=49)
    tid = _submit(s, "deposit", "100.00", "dep-key-0001")
    m = ActivityMatcher(s, source, clock=clock)
    source.add(_act("x1", TODAY, Direction.DEPOSIT, 10_000))
    assert m.run_once().matched == []
    assert s.store.get_transfer(tid).status == TransferStatus.SUBMITTED


# ── unrequested cash ─────────────────────────────────────────

def test_unexpected_deposit_booked_after_grace(svc, source, matcher, clock, flows, notifier) -> None:  # type: ignore[no-untyped-def]
    source.add(_act("u1", TODAY + timedelta(days=1), Direction.DEPOSIT, 25_000))
    clock.advance(days=1)
    assert matcher.run_once().external == []          # still inside the grace period
    clock.advance(days=2)
    report = matcher.run_once()
    assert report.external == ["u1"]
    ext = [t for t in svc.store.list_transfers() if t.provider == "external"]
    assert len(ext) == 1 and ext[0].status == TransferStatus.SETTLED
    assert ext[0].matched_activity_id == "u1" and ext[0].settled_by == "auto"
    assert flows == [250.0]
    _ledger_sums_to_zero(svc)
    assert matcher.run_once().external == []          # booked once
    assert any("Unrequested" in a.title for a in notifier.alerts)


def test_request_made_late_still_matches_during_grace(svc, source, matcher, clock) -> None:  # type: ignore[no-untyped-def]
    source.add(_act("u1", TODAY, Direction.DEPOSIT, 10_000))
    matcher.run_once()                                 # waiting
    clock.advance(hours=3)
    tid = _submit(svc, "deposit", "100.00", "dep-key-late")
    assert matcher.run_once().matched == [(tid, "u1")]


def test_history_before_baseline_never_booked(svc, source, matcher, clock) -> None:  # type: ignore[no-untyped-def]
    source.add(_act("old", TODAY - timedelta(days=10), Direction.DEPOSIT, 99_999))
    source.add(_act("same-day", TODAY, Direction.DEPOSIT, 5_000))
    clock.advance(days=5)
    assert matcher.run_once().external == []
    assert [t for t in svc.store.list_transfers() if t.provider == "external"] == []


def test_unexpected_withdrawal_lowers_baseline(svc, source, matcher, clock, flows) -> None:  # type: ignore[no-untyped-def]
    source.add(_act("w1", TODAY + timedelta(days=1), Direction.WITHDRAWAL, 7_500))
    clock.advance(days=4)
    assert matcher.run_once().external == ["w1"]
    assert flows == [-75.0]
    _ledger_sums_to_zero(svc)


# ── stale transfers ──────────────────────────────────────────

def test_stale_transfer_fails_and_late_money_is_external(svc, source, matcher, clock, flows) -> None:  # type: ignore[no-untyped-def]
    tid = _submit(svc, "deposit", "100.00", "dep-key-0001")
    clock.advance(days=11)
    assert matcher.run_once().failed == [tid]
    t = svc.store.get_transfer(tid)
    assert t.status == TransferStatus.FAILED and "10 days" in t.failure_reason
    # The money shows up after all: booked as external, so totals stay right.
    source.add(_act("late", clock.now.date(), Direction.DEPOSIT, 10_000))
    clock.advance(days=3)
    assert matcher.run_once().external == ["late"]
    assert flows == [100.0]
    _ledger_sums_to_zero(svc)


def test_settings_from_env() -> None:
    s = MatcherSettings.from_env({"TRADING_FUNDING_MATCH_WINDOW_DAYS": "3",
                                  "TRADING_FUNDING_EXTERNAL_GRACE_HOURS": "12",
                                  "TRADING_FUNDING_STALE_DAYS": "7"})
    assert (s.match_business_days, s.external_grace_hours, s.stale_days) == (3, 12.0, 7)


def test_add_business_days_skips_weekends() -> None:
    assert add_business_days(date(2026, 12, 25), 1) == date(2026, 12, 28)  # Fri → Mon
    assert add_business_days(date(2026, 12, 23), 5) == date(2026, 12, 30)


def test_source_error_never_raises(svc, matcher) -> None:  # type: ignore[no-untyped-def]
    class Broken:
        name = "broken"

        def cash_activities(self, since):  # type: ignore[no-untyped-def]
            raise RuntimeError("alpaca down")

    matcher.source = Broken()
    assert not matcher.run_once().changed


# ── Alpaca parsing ───────────────────────────────────────────

def test_parse_alpaca_activity() -> None:
    a = parse_alpaca_activity({"id": "20241111000000000::daa5", "activity_type": "CSD",
                               "date": "2024-11-11", "net_amount": "20",
                               "status": "executed"})
    assert a == CashActivity("20241111000000000::daa5", date(2024, 11, 11),
                             Direction.DEPOSIT, 2000, "executed")
    b = parse_alpaca_activity({"id": "x", "activity_type": "CSW",
                               "date": "2024-11-12T15:30:00Z", "net_amount": -0.1})
    assert (b.direction, b.amount_cents, b.on) == (Direction.WITHDRAWAL, 10, date(2024, 11, 12))
    assert parse_alpaca_activity({"id": "y", "activity_type": "DIV", "date": "2024-11-11",
                                  "net_amount": "3"}) is None


def test_alpaca_source_pages_and_sends_keys() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if "page_token" not in request.url.params:
            items = [{"id": f"2026122{i % 10}::{i}", "activity_type": "CSD",
                      "date": "2026-12-22", "net_amount": "1"} for i in range(100)]
        else:
            items = [{"id": "last", "activity_type": "CSW", "date": "2026-12-23",
                      "net_amount": "-5", "status": "canceled"}]
        return httpx.Response(200, json=items)

    src = AlpacaCashActivities("key", "secret", "https://paper-api.alpaca.markets/v2",
                               http=httpx.Client(transport=httpx.MockTransport(handler)))
    acts = src.cash_activities(date(2026, 12, 1))
    assert len(acts) == 101 and acts[-1].canceled
    assert calls[0].url.path == "/v2/account/activities"
    assert calls[0].url.params["activity_types"] == "CSD,CSW"
    assert calls[0].headers["APCA-API-KEY-ID"] == "key"
    assert calls[1].url.params["page_token"] == "20261229::99"


def test_alpaca_source_needs_keys() -> None:
    with pytest.raises(ValueError):
        AlpacaCashActivities.from_env(lambda _: None)


# ── migration v5 ─────────────────────────────────────────────

def test_v5_adds_columns_to_old_table_and_skips_missing(tmp_path) -> None:  # type: ignore[no-untyped-def]
    eng = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with eng.begin() as conn:
        _v5_transfer_match(conn)                       # no table yet: no error
        conn.execute(text("CREATE TABLE funding_transfers (transfer_id VARCHAR(64) PRIMARY KEY)"))
        _v5_transfer_match(conn)
        _v5_transfer_match(conn)                       # idempotent
        cols = {c["name"] for c in inspect(conn).get_columns("funding_transfers")}
        assert {"settled_by", "matched_activity_id"} <= cols
        conn.execute(text("INSERT INTO funding_transfers VALUES ('a', NULL, 'act')"))
        with pytest.raises(Exception):  # noqa: B017 - unique index
            conn.execute(text("INSERT INTO funding_transfers VALUES ('b', NULL, 'act')"))
