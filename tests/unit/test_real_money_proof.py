"""Real money stays locked without a proven forward record, and there is no way round it."""

from __future__ import annotations

import random
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from trading_ai.brokers.alpaca import LIVE_URL, PAPER_URL, AlpacaBroker
from trading_ai.core.exceptions import OrderRejectedError
from trading_ai.core.models import Order, OrderSide
from trading_ai.funding import store as funding_store
from trading_ai.governance import (
    GovernanceError,
    GovernanceService,
    GovernanceStore,
    Stage,
    parse_policy,
)
from trading_ai.governance.proof import (
    Check,
    Verdict,
    assess,
    live_verdict,
    lock_live_account,
)
from trading_ai.research.arena.candidates import BUILTINS
from trading_ai.research.forward.book import ACTION
from trading_ai.runtime.calendar import MarketCalendar
from trading_ai.storage.store import TradingStore
from trading_ai.strategies.base import StrategyMode
from trading_ai.strategies.registry import StrategySpec

NOW = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
SYMBOLS = ["AAPL", "MSFT"]
CALENDAR = MarketCalendar()


def sessions(count: int) -> list[date]:
    out: list[date] = []
    day = NOW.date() - timedelta(days=1)
    while len(out) < count:
        if CALENDAR.session_at(datetime.combine(day, time(17), tzinfo=UTC)) is not None:
            out.append(day)
        day -= timedelta(days=1)
    return out[::-1]


def write_record(url: str, monkeypatch: pytest.MonkeyPatch, *, days: int = 300,
                 edge: float = 0.003, source: str = "yfinance", skip_every: int = 0,
                 late: bool = False, pound: Any = lambda i: 1.25, uk_rate: float = 0.04,
                 config: Any = None, trade_every: int = 5, tbill_daily: float = 0.00015,
                 symbols: list[str] | None = None) -> Engine:
    """A forward record in which the engine's share rises ``edge`` a day on average."""
    engine = TradingStore(url).engine
    store = funding_store.FundingStore(engine)
    current = BUILTINS["champion"].config_hash()
    rng = random.Random(1)
    prices = {"AAPL": 100.0, "SPY": 100.0, "SGOV": 100.0}
    for i, day in enumerate(sessions(days)):
        moves = {"AAPL": edge + rng.gauss(0, 0.004), "SPY": rng.gauss(0, 0.01),
                 "SGOV": tbill_daily}
        bars = {}
        for sym, move in moves.items():
            before = prices[sym]
            prices[sym] = before * (1 + move)
            bars[sym] = [[day.isoformat(), before, before, prices[sym]]]
        orders = []
        if trade_every and i % trade_every == 0:
            orders = [{"symbol": "AAPL", "weight": 0.5 if (i // trade_every) % 2 else 0.6}]
        first = i == 0
        arms = {
            "champion": {"cost_bps": 7.0, "orders": orders,
                         "config": config(i) if config else current},
            "spy": {"cost_bps": 7.0, "orders": [{"symbol": "SPY", "weight": 1.0}] if first else []},
            "tbill": {"cost_bps": 2.0,
                      "orders": [{"symbol": "SGOV", "weight": 1.0}] if first else []},
        }
        if skip_every and i % skip_every == 1:
            continue
        written = datetime.combine(day, time(22), tzinfo=UTC) + timedelta(days=10 if late else 0)
        monkeypatch.setattr(funding_store, "_now", lambda written=written: written)
        store.audit("engine", ACTION, "ok", target=day.isoformat(), arms=arms, bars=bars,
                    source=source, symbols=symbols or SYMBOLS, gbpusd=pound(i), uk_rate=uk_rate)
    return engine


@pytest.fixture
def url(tmp_path: Path) -> str:
    return f"sqlite:///{(tmp_path / 'trading.db').as_posix()}"


def judge(db: Engine | None, **kw: Any) -> Verdict:
    return assess(db, symbols=kw.pop("symbols", SYMBOLS), timeframe=kw.pop("timeframe", "1d"),
                  now=kw.pop("now", NOW), **kw)


def failed(verdict: Verdict) -> set[str]:
    return {c.key for c in verdict.checks if not c.passed}


# ── the evidence ─────────────────────────────────────────────

def test_a_year_of_clear_outperformance_passes(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    verdict = judge(write_record(url, monkeypatch))
    assert verdict.passed, verdict.summary()


def test_no_record_no_database_and_a_broken_database_all_fail(url: str, tmp_path: Path) -> None:
    assert failed(judge(None)) == {"database"}
    assert failed(judge(TradingStore(url).engine)) == {"record"}
    assert not judge(create_engine(f"sqlite:///{(tmp_path / 'empty.db').as_posix()}")).passed
    assert not Verdict(()).passed


@pytest.mark.parametrize(("record", "key"), [
    ({"days": 200}, "length"),
    ({"edge": 0.0}, "cash"),
    ({"edge": 0.0004}, "cash"),                      # maybe ahead, but could be luck
    ({"source": "synthetic"}, "prices"),
    ({"source": "csv"}, "prices"),
    ({"skip_every": 10}, "gaps"),
    ({"late": True}, "gaps"),
    ({"trade_every": 100}, "trades"),
    ({"symbols": ["NVDA"]}, "symbols"),
    ({"pound": lambda i: None}, "pounds"),
    ({"tbill_daily": 0.01}, "dollars"),
])
def test_weak_evidence_fails(url: str, monkeypatch: pytest.MonkeyPatch,
                             record: dict[str, Any], key: str) -> None:
    verdict = judge(write_record(url, monkeypatch, **record))
    assert not verdict.passed and key in failed(verdict), verdict.summary()
    assert "Real money is locked" in verdict.summary()


def test_a_falling_pound_alone_is_not_skill(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    db = write_record(url, monkeypatch, edge=0.0, pound=lambda i: 1.6 * 0.998 ** i)
    assert "dollars" in failed(judge(db))


def test_interest_and_a_falling_pound_together_are_not_skill(
        url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Interest on idle cash puts this engine ahead of T-bills by total, but within luck."""
    db = write_record(url, monkeypatch, edge=0.0004, tbill_daily=0.00005,
                      pound=lambda i: 1.6 * 0.998 ** i)
    verdict = judge(db)
    messages = {c.key: c.message for c in verdict.checks}
    assert failed(verdict) == {"dollars"}
    assert "to rule out luck" in messages["dollars"]
    assert "with interest on its idle cash" in messages["cash"]


def test_a_lowered_bank_rate_setting_does_not_move_the_bar(
        url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    db = write_record(url, monkeypatch, uk_rate=0.04)
    at_four = next(c for c in judge(db).checks if c.key == "cash").message
    other = TradingStore(url.replace("trading.db", "zero.db")).url
    zero = judge(write_record(other, monkeypatch, uk_rate=0.0))
    assert next(c for c in zero.checks if c.key == "cash").message == at_four


def test_stale_record_and_wrong_setup_fail(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    db = write_record(url, monkeypatch)
    assert "fresh" in failed(judge(db, now=NOW + timedelta(days=30)))
    assert "timeframe" in failed(judge(db, timeframe="1h"))
    assert "shorting" in failed(judge(db, allow_short=True))
    assert "symbols" in failed(judge(db, symbols=["AAPL", "MSFT", "NVDA"]))


def test_changing_the_strategy_restarts_the_clock(url: str, monkeypatch: pytest.MonkeyPatch,
                                                  tmp_path: Path) -> None:
    current = BUILTINS["champion"].config_hash()
    db = write_record(url, monkeypatch, config=lambda i: "older" if i < 250 else current)
    assert "length" in failed(judge(db))             # only 50 days count
    changed = tmp_path / "strategies.yaml"
    changed.write_text(yaml.safe_dump({"strategies": [
        {"id": "composite", "kind": "composite", "mode": "live"}]}), encoding="utf-8")
    monkeypatch.setenv("TRADING_AI_STRATEGIES_FILE", str(changed))
    assert failed(judge(db)) == {"setup"}


def test_an_edited_record_fails(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    db = write_record(url, monkeypatch)
    with db.begin() as conn:
        for name in conn.execute(text("SELECT name FROM sqlite_master WHERE type='trigger'")):
            conn.execute(text(f"DROP TRIGGER {name[0]}"))
        conn.execute(text("UPDATE audit_log SET detail = replace(detail, 'yfinance', 'alpaca') "
                          "WHERE id = 5"))
    assert failed(judge(db)) == {"chain"}


# ── the broker lock ──────────────────────────────────────────

class Api:
    def __init__(self, held: dict[str, float] | None = None, broken: bool = False) -> None:
        self.held, self.broken, self.sent = held or {}, broken, 0

    def get_open_position(self, symbol: str) -> SimpleNamespace:
        if self.broken:
            raise TimeoutError("read timed out")
        if symbol not in self.held:
            raise RuntimeError("position does not exist")
        qty = self.held[symbol]
        return SimpleNamespace(symbol=symbol, qty=str(qty), side="long" if qty > 0 else "short",
                               avg_entry_price="100", current_price="100")


def broker(api: Api, base_url: str = LIVE_URL) -> AlpacaBroker:
    b = AlpacaBroker(api_key="k", secret_key="s", base_url=base_url)
    b._api, b._connected = api, True
    return b


def allowed(b: AlpacaBroker, side: OrderSide, qty: float) -> bool:
    try:
        b._check_real_money(Order("AAPL", side, qty))
    except OrderRejectedError as exc:
        assert "Real money is locked" in str(exc)
        return False
    return True


@pytest.mark.parametrize("base_url", [LIVE_URL, LIVE_URL + "/v2", "https://proxy.example/paper",
                                      "https://api.alpaca.markets/?paper"])
def test_a_live_account_with_no_proof_attached_cannot_open(base_url: str) -> None:
    api = Api()
    b = broker(api, base_url)
    with pytest.raises(OrderRejectedError, match="Real money is locked"):
        b.submit_order(Order("AAPL", OrderSide.BUY, 1))       # the real order path
    assert api.sent == 0 and not allowed(b, OrderSide.SELL, 1)   # no short either


def test_paper_is_not_affected() -> None:
    assert allowed(broker(Api(), PAPER_URL), OrderSide.BUY, 1)


def test_locked_account_can_only_shrink_a_position() -> None:
    b = broker(Api({"AAPL": 10}))
    assert allowed(b, OrderSide.SELL, 10) and allowed(b, OrderSide.SELL, 4)
    assert not allowed(b, OrderSide.SELL, 11) and not allowed(b, OrderSide.BUY, 1)
    blind = broker(Api(broken=True))
    assert not allowed(blind, OrderSide.SELL, 1) and not allowed(blind, OrderSide.BUY, 1)
    half = Api({"AAPL": 10})                       # one lookup fails, the list still works
    listed = [half.get_open_position("AAPL")]
    half.broken = True
    half.get_all_positions = lambda: listed        # type: ignore[attr-defined]
    b = broker(half)
    assert allowed(b, OrderSide.SELL, 10) and not allowed(b, OrderSide.SELL, 11)


def test_only_a_passing_verdict_unlocks() -> None:
    b = broker(Api())

    def boom() -> Verdict:
        raise RuntimeError("no")

    for proof in (boom, lambda: Verdict(()), lambda: Verdict((Check("x", False, "No."),)),
                  lambda: True, lambda: SimpleNamespace(passed="yes")):
        b.require_live_proof(proof)
        assert not allowed(b, OrderSide.BUY, 1)
    b.require_live_proof(lambda: Verdict((Check("x", True, "Yes."),)))
    assert allowed(b, OrderSide.BUY, 1)


def test_confirmation_alone_does_not_start_a_live_engine(
        url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRADING_AI_CONFIRM_LIVE", "I_UNDERSTAND_REAL_MONEY")
    for no_db in (False, True):
        b = broker(Api())
        b.get_positions = list                                     # type: ignore[method-assign]
        refusal = lock_live_account(b, db_url=url, no_db=no_db, symbols=SYMBOLS,
                                    timeframe="1d", allow_short=False)
        assert refusal is not None and "Real money is locked" in refusal
        assert not allowed(b, OrderSide.BUY, 1)


def test_holding_positions_starts_sell_only(url: str) -> None:
    b = broker(Api({"AAPL": 5}))
    b.get_positions = lambda: [object()]                           # type: ignore[method-assign,list-item,return-value]
    alerts: list[str] = []
    assert lock_live_account(b, db_url=url, no_db=False, symbols=SYMBOLS, timeframe="1d",
                             allow_short=False, alert=alerts.append) is None
    assert "sell-only" in alerts[0]
    assert allowed(b, OrderSide.SELL, 5) and not allowed(b, OrderSide.BUY, 1)


def test_proof_still_needs_the_phone_approval(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    db = write_record(url, monkeypatch)
    verdict = live_verdict(db, symbols=SYMBOLS, timeframe="1d")
    assert "approval" in failed(verdict)


@pytest.mark.parametrize("mode", ["shadow", "paper"])
def test_a_strategy_outside_the_record_cannot_be_approved_into_it(
        url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    yaml_file = tmp_path / "strategies.yaml"
    yaml_file.write_text(yaml.safe_dump({"strategies": [
        {"id": "composite", "kind": "composite", "mode": "live"},
        {"id": "extra", "kind": "tsmom", "mode": mode}]}), encoding="utf-8")
    monkeypatch.setenv("TRADING_AI_STRATEGIES_FILE", str(yaml_file))
    db = write_record(url, monkeypatch)
    store = GovernanceStore(db)
    store.create_tables()
    store.seed("composite", Stage.LIVE_SMALL, NOW)
    store.seed("extra", Stage.PAPER, NOW)
    b = broker(Api())
    b.get_positions = list                                         # type: ignore[method-assign]
    monkeypatch.setattr("trading_ai.governance.proof.assess",
                        lambda *a, **k: Verdict((Check("x", True, "Yes."),)))
    assert lock_live_account(b, db_url=url, no_db=False, symbols=SYMBOLS, timeframe="1d",
                             allow_short=False) is None
    assert allowed(b, OrderSide.BUY, 1)
    assert store.move("extra", Stage.PAPER, Stage.LIVE_SMALL, "promote", NOW, "device:1")
    assert not allowed(b, OrderSide.BUY, 1)          # at once, not at the next recheck
    assert "approval" in failed(live_verdict(db, symbols=SYMBOLS, timeframe="1d"))


# ── the promotion gate ───────────────────────────────────────

@pytest.mark.parametrize("policy", [{}, {"gates": {"live_small": {}}},
                                    {"gates": {"live_small": {"min_days": 0}}}])
def test_no_policy_file_can_promote_to_live_without_proof(
        url: str, policy: dict[str, Any]) -> None:
    store = GovernanceStore(TradingStore(url).engine)
    store.create_tables()
    records = SimpleNamespace(record=lambda *a: SimpleNamespace(days=1, unpriced=None))
    service = GovernanceService(
        store, parse_policy(policy), records,   # type: ignore[arg-type]
        {"composite": StrategySpec(id="composite", kind="composite", mode=StrategyMode.LIVE)})
    service.sync()
    assert service.stage_of("composite") is Stage.PAPER
    with pytest.raises(GovernanceError) as refused:
        service.request_promotion("composite", "device:1")
    gate = next(g for g in refused.value.gates if g.name == "real_money_proof")
    assert not gate.passed and "No forward paper record yet" in (gate.note or "")


# ── the command line ─────────────────────────────────────────

def test_run_live_with_every_confirmation_is_refused(
        url: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    from click.testing import CliRunner

    from trading_ai.main import cli

    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "s")
    monkeypatch.setenv("TRADING_AI_CONFIRM_LIVE", "I_UNDERSTAND_REAL_MONEY")
    monkeypatch.setattr(AlpacaBroker, "connect", lambda self: None)
    monkeypatch.setattr(AlpacaBroker, "get_positions", lambda self: [])
    monkeypatch.setattr(AlpacaBroker, "get_account",
                        lambda self: SimpleNamespace(equity=1000.0, cash=1000.0, account_id="a"))
    result = CliRunner().invoke(cli, ["run", "--broker", "alpaca", "--live", "--confirm-live",
                                      "--timeframe", "1d", "--db", url])
    assert result.exit_code == 1, result.output
    assert "Real money is locked" in result.output
    assert "Strategy :" not in result.output      # nothing was built, nothing traded
