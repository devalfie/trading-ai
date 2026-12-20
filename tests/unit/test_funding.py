"""Deposits and withdrawals: rules, ledger, audit, engine hooks and API."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_limits import _engine
from trading_ai.api.app import create_app
from trading_ai.api.config import ApiConfigError, ApiSettings
from trading_ai.brokers.paper import PaperBroker
from trading_ai.funding import (
    FundingError,
    FundingLimits,
    FundingService,
    FundingStore,
    ManualProvider,
    SimulatedProvider,
    TransferStatus,
    format_cents,
    parse_amount,
)
from trading_ai.risk.limits import CircuitBreaker, TradingLimits
from trading_ai.storage import TradingStore

READ, CONTROL, MONEY = "r" * 40, "c" * 40, "m" * 40


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: float) -> None:
        self.now += timedelta(**kw)


@pytest.fixture
def db(tmp_path):
    st = TradingStore(f"sqlite:///{tmp_path / 'f.db'}")
    yield st
    st.dispose()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def broker() -> PaperBroker:
    b = PaperBroker(initial_capital=10_000.0)
    b.connect()
    return b


def _svc(db, broker, clock, provider=None, flows=None, **limits):  # noqa: ANN001, ANN003
    return FundingService(
        FundingStore(db.engine), provider or SimulatedProvider(broker),
        available_cash=lambda: broker.get_account().cash,
        limits=FundingLimits(**limits), clock=clock,
        on_flow=(lambda amt, t: flows.append(amt)) if flows is not None else None)


def _ready_account(svc, clock):  # noqa: ANN001
    acct = svc.add_bank_account("Main", "1234")
    clock.advance(hours=49)
    return acct


# ── amounts ─────────────────────────────────────────────────

def test_parse_amount() -> None:
    assert parse_amount("12.34") == 1234 and parse_amount(5) == 500
    for bad in ("0", "-1", "1.234", "abc", "NaN", "inf"):
        with pytest.raises(FundingError):
            parse_amount(bad)
    assert format_cents(123456) == "1,234.56" and format_cents(-5) == "-0.05"


def test_limits_from_env() -> None:
    lim = FundingLimits.from_env({"TRADING_FUNDING_MAX_WITHDRAWAL": "500",
                                  "TRADING_FUNDING_COOLING_OFF_HOURS": "72"})
    assert lim.max_withdrawal_cents == 50_000 and lim.cooling_off_hours == 72


# ── bank accounts ───────────────────────────────────────────

def test_bank_account_validation(db, broker, clock) -> None:
    svc = _svc(db, broker, clock)
    with pytest.raises(FundingError):
        svc.add_bank_account("Main", "12345678")    # never store a full number
    with pytest.raises(FundingError):
        svc.add_bank_account("", "1234")


def test_cooling_off_blocks_withdrawal_not_deposit(db, broker, clock) -> None:
    svc = _svc(db, broker, clock)
    acct = svc.add_bank_account("Main", "1234")
    with pytest.raises(FundingError) as e:
        svc.request("withdrawal", "10", acct.account_id, "key-00001", "t")
    assert e.value.code == "cooling_off"
    t, _ = svc.request("deposit", "10", acct.account_id, "key-00002", "t")
    assert t.status == TransferStatus.AWAITING_CONFIRMATION


def test_disabled_account_refused(db, broker, clock) -> None:
    svc = _svc(db, broker, clock)
    acct = _ready_account(svc, clock)
    svc.disable_bank_account(acct.account_id)
    with pytest.raises(FundingError) as e:
        svc.request("deposit", "10", acct.account_id, "key-00001", "t")
    assert e.value.code == "unknown_account"


# ── happy paths with the simulated provider ─────────────────

def test_deposit_and_withdrawal_round_trip(db, broker, clock) -> None:
    flows: list[float] = []
    svc = _svc(db, broker, clock, flows=flows)
    acct = _ready_account(svc, clock)

    t, ch = svc.request("deposit", "2500.00", acct.account_id, "dep-000001", "phone")
    assert broker.get_account().cash == 10_000           # nothing moves before confirm
    t = svc.confirm(t.transfer_id, ch, "2500", "phone")
    assert t.status == TransferStatus.SETTLED
    assert broker.get_account().cash == pytest.approx(12_500)

    w, ch = svc.request("withdrawal", "750.50", acct.account_id, "wd-0000001", "phone")
    w = svc.confirm(w.transfer_id, ch, "750.50", "phone")
    assert w.status == TransferStatus.SETTLED
    assert broker.get_account().cash == pytest.approx(11_749.50)
    assert flows == [2500.0, -750.5]

    bal = svc.store.balances()
    assert bal["cash"] == 250_000 - 75_050
    assert bal[f"bank:{acct.account_id}"] == -250_000 + 75_050
    assert bal.get("transit:deposit", 0) == 0 and bal.get("transit:withdrawal", 0) == 0
    assert sum(bal.values()) == 0                       # double entry always balances
    s = svc.summary()
    assert s["net_deposited"] == pytest.approx(1749.50) and s["withdrawn_today"] == 750.50
    assert sorted(f.amount for f in svc.flows()) == [-750.5, 2500.0]


# ── confirmation rules ──────────────────────────────────────

def test_confirm_needs_challenge_and_typed_amount(db, broker, clock) -> None:
    svc = _svc(db, broker, clock)
    acct = _ready_account(svc, clock)
    t, ch = svc.request("withdrawal", "100", acct.account_id, "wd-0000001", "phone")
    for challenge, amount in (("wrong", "100"), (ch, "1000"), (ch, "abc")):
        with pytest.raises(FundingError) as e:
            svc.confirm(t.transfer_id, challenge, amount, "phone")
        assert e.value.code == "confirmation_mismatch"
    assert broker.get_account().cash == 10_000
    assert svc.confirm(t.transfer_id, ch, "100.00", "phone").status == TransferStatus.SETTLED
    with pytest.raises(FundingError) as e:                # no double submit
        svc.confirm(t.transfer_id, ch, "100", "phone")
    assert e.value.code == "not_awaiting_confirmation"
    assert broker.get_account().cash == pytest.approx(9_900)


def test_too_many_wrong_confirmations_cancels(db, broker, clock) -> None:
    svc = _svc(db, broker, clock)
    acct = _ready_account(svc, clock)
    t, ch = svc.request("withdrawal", "100", acct.account_id, "wd-0000001", "phone")
    for _ in range(5):
        with pytest.raises(FundingError):
            svc.confirm(t.transfer_id, "nope", "100", "phone")
    assert svc.store.get_transfer(t.transfer_id).status == TransferStatus.CANCELLED
    with pytest.raises(FundingError):
        svc.confirm(t.transfer_id, ch, "100", "phone")


def test_challenge_expires(db, broker, clock) -> None:
    svc = _svc(db, broker, clock)
    acct = _ready_account(svc, clock)
    t, ch = svc.request("deposit", "100", acct.account_id, "dep-000001", "phone")
    clock.advance(seconds=301)
    with pytest.raises(FundingError) as e:
        svc.confirm(t.transfer_id, ch, "100", "phone")
    assert e.value.code == "not_awaiting_confirmation"
    assert svc.store.get_transfer(t.transfer_id).status == TransferStatus.EXPIRED


def test_cancel(db, broker, clock) -> None:
    svc = _svc(db, broker, clock)
    acct = _ready_account(svc, clock)
    t, _ = svc.request("deposit", "100", acct.account_id, "dep-000001", "phone")
    assert svc.cancel(t.transfer_id, "phone").status == TransferStatus.CANCELLED
    with pytest.raises(FundingError):
        svc.cancel(t.transfer_id, "phone")


# ── idempotency ─────────────────────────────────────────────

def test_idempotent_request(db, broker, clock) -> None:
    svc = _svc(db, broker, clock)
    acct = _ready_account(svc, clock)
    t1, ch1 = svc.request("deposit", "100", acct.account_id, "same-key-1", "phone")
    t2, ch2 = svc.request("deposit", "100", acct.account_id, "same-key-1", "phone")
    assert t1.transfer_id == t2.transfer_id and ch1 != ch2
    with pytest.raises(FundingError):                     # old challenge replaced
        svc.confirm(t1.transfer_id, ch1, "100", "phone")
    with pytest.raises(FundingError) as e:
        svc.request("deposit", "200", acct.account_id, "same-key-1", "phone")
    assert e.value.code == "idempotency_conflict"
    svc.confirm(t1.transfer_id, ch2, "100", "phone")
    t3, ch3 = svc.request("deposit", "100", acct.account_id, "same-key-1", "phone")
    assert t3.status == TransferStatus.SETTLED and ch3 == ""


# ── caps ────────────────────────────────────────────────────

def test_caps(db, broker, clock) -> None:
    svc = _svc(db, broker, clock, max_withdrawal_cents=50_000,
               max_daily_withdrawal_cents=80_000, max_deposit_cents=100_000)
    acct = _ready_account(svc, clock)
    with pytest.raises(FundingError) as e:
        svc.request("withdrawal", "500.01", acct.account_id, "wd-0000001", "p")
    assert e.value.code == "over_limit"
    with pytest.raises(FundingError):
        svc.request("deposit", "1000.01", acct.account_id, "dp-0000001", "p")
    t, ch = svc.request("withdrawal", "500", acct.account_id, "wd-0000002", "p")
    svc.confirm(t.transfer_id, ch, "500", "p")
    with pytest.raises(FundingError) as e:
        svc.request("withdrawal", "300.01", acct.account_id, "wd-0000003", "p")
    assert e.value.code == "daily_limit"
    clock.advance(days=1)
    svc.request("withdrawal", "300.01", acct.account_id, "wd-0000004", "p")


def test_withdrawal_cannot_exceed_cash(db, broker, clock) -> None:
    svc = _svc(db, broker, clock, max_withdrawal_cents=10**9, max_daily_withdrawal_cents=10**9)
    acct = _ready_account(svc, clock)
    t, ch = svc.request("withdrawal", "10000.01", acct.account_id, "wd-0000001", "p")
    with pytest.raises(FundingError) as e:
        svc.confirm(t.transfer_id, ch, "10000.01", "p")
    assert e.value.code == "insufficient_cash"


def test_max_pending(db, broker, clock) -> None:
    svc = _svc(db, broker, clock, max_pending=2)
    acct = _ready_account(svc, clock)
    svc.request("deposit", "1", acct.account_id, "dp-0000001", "p")
    svc.request("deposit", "1", acct.account_id, "dp-0000002", "p")
    with pytest.raises(FundingError) as e:
        svc.request("deposit", "1", acct.account_id, "dp-0000003", "p")
    assert e.value.code == "too_many_pending"


# ── manual provider (real broker without a transfer API) ────

def test_manual_withdrawal_flow_and_flow_timing(db, broker, clock) -> None:
    flows: list[float] = []
    svc = _svc(db, broker, clock, provider=ManualProvider(), flows=flows)
    acct = _ready_account(svc, clock)
    w, ch = svc.request("withdrawal", "200", acct.account_id, "wd-0000001", "p")
    w = svc.confirm(w.transfer_id, ch, "200", "p")
    assert w.status == TransferStatus.SUBMITTED and w.provider_ref.startswith("manual-")
    assert flows == [-200.0]                                 # counted from confirmation
    assert svc.summary()["available_to_withdraw"] == pytest.approx(9_800)
    assert svc.summary()["pending_withdrawals"] == 200

    # operator marks it failed from the CLI (another process) → engine told on next refresh
    other = _svc(db, broker, clock, provider=ManualProvider())
    other.mark_failed(w.transfer_id, "bank rejected")
    svc.refresh()
    assert flows == [-200.0, 200.0]
    assert sum(svc.store.balances().values()) == 0

    d, ch = svc.request("deposit", "50", acct.account_id, "dp-0000001", "p")
    svc.confirm(d.transfer_id, ch, "50", "p")
    assert flows == [-200.0, 200.0]                          # deposit counts on arrival
    other.mark_settled(d.transfer_id)
    svc.refresh()
    assert flows[-1] == 50.0
    # restart: nothing re-applied
    restarted: list[float] = []
    _svc(db, broker, clock, provider=ManualProvider(), flows=restarted).refresh()
    assert restarted == []


def test_provider_error_leaves_transfer_for_human(db, broker, clock) -> None:
    class Boom(ManualProvider):
        def submit(self, transfer, bank):  # noqa: ANN001, ANN201
            raise TimeoutError("no response")
    svc = _svc(db, broker, clock, provider=Boom())
    acct = _ready_account(svc, clock)
    t, ch = svc.request("deposit", "10", acct.account_id, "dp-0000001", "p")
    t = svc.confirm(t.transfer_id, ch, "10", "p")
    assert t.status == TransferStatus.SUBMITTED and "check manually" in t.failure_reason
    assert svc.store.audit_entries(1)[0]["result"] == "error"


def test_audit_log_records_refusals(db, broker, clock) -> None:
    svc = _svc(db, broker, clock)
    acct = svc.add_bank_account("Main", "1234")
    with pytest.raises(FundingError):
        svc.request("withdrawal", "10", acct.account_id, "wd-0000001", "phone-funding")
    entries = svc.store.audit_entries(10)
    assert entries[0]["action"] == "funding.withdrawal.request"
    assert entries[0]["result"] == "refused" and entries[0]["detail"]["code"] == "cooling_off"
    assert entries[1]["action"] == "funding.bank_account.add"


# ── engine / breaker integration ────────────────────────────

def test_withdrawal_does_not_trip_circuit_breaker() -> None:
    br = CircuitBreaker(TradingLimits(daily_loss_limit_pct=0.03))
    br.update(10_000)
    br.record_flow(-2_000)
    assert br.update(8_000) is None and not br.tripped
    assert br.update(7_700) is not None                     # a real 3.75% loss still trips


def test_engine_record_cash_flow() -> None:
    eng, broker = _engine(TradingLimits(daily_loss_limit_pct=0.01))
    assert eng.check_risk() is None
    broker.adjust_cash(-50_000)
    eng.record_cash_flow(-50_000)
    assert eng.check_risk() is None
    assert eng.portfolio_snapshot().total_pnl == pytest.approx(0.0)
    assert eng.activity.recent(1)[0].kind == "funding"


# ── API ─────────────────────────────────────────────────────

def _client(svc, money: str | None = MONEY) -> TestClient:  # noqa: ANN001
    eng, _ = _engine()
    settings = ApiSettings(token=READ, control_token=CONTROL, funding_token=money)
    return TestClient(create_app(eng, settings, funding=svc), client=("127.0.0.1", 1))


def _h(t: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {t}"}


def test_funding_token_must_be_distinct() -> None:
    with pytest.raises(ApiConfigError):
        ApiSettings(token=READ, control_token=CONTROL, funding_token=CONTROL)
    with pytest.raises(ApiConfigError):
        ApiSettings(token=READ, funding_token="short")


def test_api_full_withdrawal_flow(db, broker, clock) -> None:
    svc = _svc(db, broker, clock)
    acct = _ready_account(svc, clock)
    c = _client(svc)
    summary = c.get("/api/v1/funding", headers=_h(READ)).json()
    assert summary["transfers_enabled"] and summary["accounts"][0]["last4"] == "1234"
    assert summary["provider"] == "simulated"

    body = {"direction": "withdrawal", "amount": "120.00",
            "bank_account_id": acct.account_id, "idempotency_key": "app-0000001"}
    for token in (READ, CONTROL):
        assert c.post("/api/v1/funding/transfers", json=body, headers=_h(token)).status_code == 403
    r = c.post("/api/v1/funding/transfers", json=body, headers=_h(MONEY))
    assert r.status_code == 201
    tid, ch = r.json()["transfer"]["transfer_id"], r.json()["challenge"]
    assert r.json()["transfer"]["confirm_by"].endswith("Z")

    bad = c.post(f"/api/v1/funding/transfers/{tid}/confirm",
                 json={"challenge": ch, "amount": "1200"}, headers=_h(MONEY))
    assert bad.status_code == 403 and bad.json()["code"] == "confirmation_mismatch"
    ok = c.post(f"/api/v1/funding/transfers/{tid}/confirm",
                json={"challenge": ch, "amount": "120"}, headers=_h(MONEY))
    assert ok.status_code == 200 and ok.json()["status"] == "settled"
    assert broker.get_account().cash == pytest.approx(9_880)

    listed = c.get("/api/v1/funding/transfers", headers=_h(READ)).json()
    assert listed[0]["transfer_id"] == tid and listed[0]["amount"] == 120.0


def test_api_funding_disabled_without_token(db, broker, clock) -> None:
    svc = _svc(db, broker, clock)
    acct = _ready_account(svc, clock)
    c = _client(svc, money=None)
    assert c.get("/api/v1/funding", headers=_h(READ)).json()["transfers_enabled"] is False
    body = {"direction": "deposit", "amount": "1", "bank_account_id": acct.account_id,
            "idempotency_key": "app-0000001"}
    assert c.post("/api/v1/funding/transfers", json=body, headers=_h(READ)).status_code == 403


def test_api_without_funding_service() -> None:
    eng, _ = _engine()
    c = TestClient(create_app(eng, ApiSettings(token=READ)), client=("127.0.0.1", 1))
    assert c.get("/api/v1/funding", headers=_h(READ)).status_code == 404
