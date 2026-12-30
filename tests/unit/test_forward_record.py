"""The forward record: written before outcomes, tamper evident, scored from itself."""

from __future__ import annotations

import threading
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine, text

import trading_ai.funding.store as funding_store
from trading_ai.research.arena.candidates import BUILTINS, Candidate
from trading_ai.research.forward import arms, controls, recorder, report
from trading_ai.research.forward.book import Account, Book, DayRecord, next_open, replay
from trading_ai.runtime.calendar import MarketCalendar, NyseTable

CAL = MarketCalendar(nyse=NyseTable())
DAYS = [d for d in pd.bdate_range("2023-01-02", "2026-06-30", tz="UTC")
        if NyseTable().session(d.date()) is not None]


class FakeProvider:
    name = "fake"

    def __init__(self) -> None:
        self.frames: dict[str, pd.DataFrame] = {}

    def get_bars(self, symbol, timeframe=None, start=None, end=None, limit=None):
        if symbol not in self.frames:
            rng = np.random.default_rng(sum(map(ord, symbol)))
            drift, vol = (0.00015, 0.0001) if symbol == "SGOV" else (0.0008, 0.012)
            close = 100 * np.cumprod(1 + rng.normal(drift, vol, len(DAYS)))
            opened = np.r_[100.0, close[:-1]]
            self.frames[symbol] = pd.DataFrame(
                {"open": opened, "high": np.maximum(opened, close) * 1.001,
                 "low": np.minimum(opened, close) * 0.999, "close": close, "volume": 5e6},
                index=pd.DatetimeIndex(DAYS))
        df = self.frames[symbol]
        return df[(df.index.date >= start.date()) & (df.index.date <= end.date())]


@pytest.fixture
def db(tmp_path):
    return create_engine(f"sqlite:///{tmp_path / 'f.db'}")


def evening(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 23, 0, tzinfo=UTC)


def record(db, monkeypatch, day: date, provider, candidates=(), now=None, symbols=("AAPL",),
           **kwargs):
    now = now or evening(day)
    monkeypatch.setattr(funding_store, "_now", lambda: now)
    return recorder.record_day(db, provider, symbols, candidates, arms.benchmarks(),
                               calendar=CAL, now=now, **kwargs)


def dates(start: str, n: int) -> list[date]:
    i = next(i for i, d in enumerate(DAYS) if d.date() >= date.fromisoformat(start))
    return [d.date() for d in DAYS[i:i + n]]


# ── the book ──────────────────────────────────────────────────

def rec(asof, orders, bars, written=None, cost=0.0):
    return DayRecord(date.fromisoformat(asof), written or evening(date.fromisoformat(asof)),
                     {"a": {"cost_bps": cost, "orders": orders}}, bars)


def test_orders_fill_at_next_open_and_earn_from_there():
    book = replay([
        rec("2026-03-02", [{"symbol": "X", "weight": 1.0}], {"X": [["2026-03-02", 9, 9, 10]]}),
        rec("2026-03-03", [], {"X": [["2026-03-03", 10, 20, 22]]}),     # gaps up, then +10%
        rec("2026-03-04", [], {"X": [["2026-03-04", 22, 11, 11]]}),
    ], CAL)
    assert [round(v, 6) for _, v in book.accounts["a"].curve] == [1.0, 1.1, 0.55]


def test_no_margin_and_costs_are_charged():
    book = replay([
        rec("2026-03-02", [{"symbol": "X", "weight": 1.0}], {}, cost=10),
        rec("2026-03-03", [], {"X": [["2026-03-03", 10, 10, 10]]}, cost=10),
    ], CAL)
    acct = book.accounts["a"]
    assert acct.cash >= -1e-12
    assert acct.equity == pytest.approx(1 / 1.001)


def test_record_written_after_the_next_open_is_ignored():
    late = next_open(CAL, date(2026, 3, 2)) + timedelta(minutes=1)
    book = replay([
        rec("2026-03-02", [{"symbol": "X", "weight": 1.0}], {}, written=late),
        rec("2026-03-03", [], {"X": [["2026-03-03", 10, 10, 20]]}),
    ], CAL)
    assert book.late == [date(2026, 3, 2)]
    assert book.accounts["a"].equity == 1.0


# ── the recorder ──────────────────────────────────────────────

def test_one_row_per_day_and_never_after_the_next_open(db, monkeypatch):
    d1, d2 = dates("2026-03-02", 2)
    provider = FakeProvider()
    first = record(db, monkeypatch, d1, provider)
    assert first.orders["spy"] == [{"symbol": "SPY", "weight": 1.0, "reason": "buy"}]
    assert first.orders["tbill"][0]["symbol"] == "SGOV"
    with pytest.raises(recorder.NotRecordedError, match="already recorded"):
        record(db, monkeypatch, d1, provider)
    with pytest.raises(recorder.NotRecordedError, match="too late"):
        record(db, monkeypatch, d2, provider,
               now=next_open(CAL, d2) + timedelta(minutes=5))
    assert len(recorder.load_records(db)) == 1


def test_stale_data_writes_nothing(db, monkeypatch):
    d1, d2 = dates("2026-03-02", 2)
    provider = FakeProvider()
    provider.get_bars("AGG", start=datetime(2023, 1, 1), end=datetime(2026, 6, 1))
    provider.frames["AGG"] = provider.frames["AGG"].loc[:str(d1)]
    with pytest.raises(recorder.NotRecordedError, match="AGG has no bar"):
        record(db, monkeypatch, d2, provider)
    assert recorder.load_records(db) == []


def test_benchmarks_hold_and_sixty_forty_rebalances_monthly(db, monkeypatch):
    provider = FakeProvider()
    by_day = {d: record(db, monkeypatch, d, provider).orders for d in dates("2026-03-30", 4)}
    april = date(2026, 4, 1)
    for day, orders in list(by_day.items())[1:]:
        assert orders["spy"] == []
        assert bool(orders["sixty_forty"]) == (day == april)


def test_missed_days_still_count_and_report_is_reproducible(db, monkeypatch):
    provider = FakeProvider()
    days = dates("2026-01-05", 60)
    recorded = [d for i, d in enumerate(days) if i not in (10, 11)]
    for d in recorded:
        record(db, monkeypatch, d, provider)
    rep = report.build(db, CAL)
    assert rep.chain.ok and rep.missed == 2 and rep.late == 0
    spy = next(s for s in rep.scores if s.name == "spy")
    close, opened = provider.frames["SPY"]["close"], provider.frames["SPY"]["open"]
    held = close.loc[str(days[-1])] / opened.loc[str(days[1])]
    assert spy.days == 59
    assert spy.total_return == pytest.approx(held / 1.0007 - 1, rel=1e-4)
    assert spy.return_ci[0] < spy.return_ci[1] and spy.sharpe is not None
    tbill = next(s for s in rep.scores if s.name == "tbill")
    assert tbill.sharpe is None          # it is the zero line
    assert "Sharpe (95%)" in report.markdown(rep)


def test_tampering_is_reported(db, monkeypatch):
    provider = FakeProvider()
    for d in dates("2026-03-02", 2):
        record(db, monkeypatch, d, provider)
    with db.begin() as conn:
        conn.execute(text("UPDATE audit_log SET detail = replace(detail, 'SPY', 'QQQ') "
                          "WHERE id = 1"))
        # keep the rows readable, only the contents changed
    rep = report.build(db, CAL)
    assert not rep.chain.ok
    assert "AUDIT CHAIN BROKEN" in report.markdown(rep)


def test_short_record_claims_nothing(db, monkeypatch):
    provider = FakeProvider()
    for d in dates("2026-03-02", 5):
        record(db, monkeypatch, d, provider)
    rep = report.build(db, CAL)
    assert all(s.sharpe is None and s.return_ci is None for s in rep.scores)


def test_engine_arms_replay_the_live_engine(db, monkeypatch):
    provider = FakeProvider()
    cands = [BUILTINS["champion"], BUILTINS["tsmom_12_1"]]
    symbols = ("AAPL", "MSFT", "NVDA")
    results = [record(db, monkeypatch, d, provider, cands, symbols=symbols)
               for d in dates("2026-02-02", 8)]
    ordered = [o for r in results for o in r.orders["tsmom_12_1"]]
    assert ordered, "tsmom never traded on a rising tape"
    assert all(0 <= o["weight"] <= 0.11 for o in ordered)     # inside the per-stock cap
    assert not [o for o in ordered if o["reason"] == "reconcile"]
    acct = replay(recorder.load_records(db), CAL).accounts["tsmom_12_1"]
    assert acct.holdings and acct.cash > 0
    assert len(acct.configs) == 1


def test_challengers_include_shadow_strategies():
    names = [c.name for c in arms.engine_candidates()]
    assert names[:2] == ["champion", "tsmom_12_1"]
    assert "ma_cross_20_50" in names and "composite" not in names
    assert len(names) == len(set(names))


# ── fair yardsticks ───────────────────────────────────────────

def test_index_and_cash_matches_the_worst_fall():
    rng = np.random.default_rng(1)
    index = pd.Series(rng.normal(0.0003, 0.01, 250))
    cash = pd.Series(0.0001, index=index.index)
    target = controls.worst_fall(index.to_numpy()) / 4
    weight, mix = controls.index_and_cash(index, cash, target)
    assert 0 < weight < 1
    assert controls.worst_fall(mix.to_numpy()) == pytest.approx(target, rel=1e-6)
    assert controls.index_and_cash(index, cash, -0.99)[0] == 1.0
    safe = controls.index_and_cash(index, cash, 0.0)[1]
    assert controls.worst_fall(safe.to_numpy()) == 0.0


def test_random_pickers_copy_days_and_sizes_but_not_names():
    pool = ("X", "Y", "Z")

    def day(asof, orders):
        bars = {s: [[asof, 10, 10, 10]] for s in ("A", *pool)}
        return DayRecord(date.fromisoformat(asof), evening(date.fromisoformat(asof)),
                         {"champion": {"cost_bps": 0, "orders": orders}}, bars,
                         pool=pool, seed=1)

    records = [day("2026-03-02", [{"symbol": "A", "weight": 0.05}]), day("2026-03-03", []),
               day("2026-03-04", [{"symbol": "A", "weight": 0.0}]), day("2026-03-05", [])]
    book = controls.random_pickers(records, CAL, "champion", 30)
    for acct in book.accounts.values():
        assert acct.invested == [pytest.approx(0.05), pytest.approx(0.05), 0.0]
        assert acct.trades == 2 and not acct.holdings
    again = controls.random_pickers(records, CAL, "champion", 30)
    assert [a.curve for a in again.accounts.values()] == [a.curve for a in book.accounts.values()]


def test_trend_rule_switches_with_the_average(db, monkeypatch):
    provider = FakeProvider()
    rule = arms.TrendRule()
    d1, d2, d3 = dates("2026-03-02", 3)
    provider.get_bars("SPY", start=datetime(2023, 1, 1), end=datetime(2026, 6, 30))
    frame = provider.frames["SPY"]
    frame.loc[frame.index.date <= d1, "close"] = np.linspace(50, 100, (frame.index.date <= d1).sum())
    frame.loc[frame.index.date > d1, "close"] = 10.0
    first = record(db, monkeypatch, d1, provider, trend=rule).orders["trend_200"]
    assert first[-1] == {"symbol": "SPY", "weight": 1.0, "reason": "switch"}
    second = record(db, monkeypatch, d2, provider, trend=rule).orders["trend_200"]
    assert second[-1]["symbol"] == "SGOV"
    assert record(db, monkeypatch, d3, provider, trend=rule).orders["trend_200"] == []


def test_scan_arm_only_opens_shortlisted_names(db, monkeypatch):
    provider = FakeProvider()
    tsmom = Candidate("champion", strategies=BUILTINS["tsmom_12_1"].strategies)
    cands = [tsmom]
    picks = ["NVDA", "MISSING"]
    provider.frames["MISSING"] = pd.DataFrame(
        columns=["open", "high", "low", "close", "volume"], index=pd.DatetimeIndex([], tz="UTC"))
    orders = []
    for d in dates("2026-02-02", 6):
        orders += record(db, monkeypatch, d, provider, cands, symbols=("AAPL", "MSFT"),
                         shortlist=picks, pool=("KO", "PEP")).orders["scan"]
    assert {o["symbol"] for o in orders} == {"NVDA"}
    rows = recorder.load_records(db)
    assert rows[-1].shortlist == ("NVDA",) and "NVDA" in rows[-1].bars
    # an empty shortlist still manages what is held, and opens nothing new
    held = record(db, monkeypatch, dates("2026-02-02", 7)[-1], provider, cands,
                  symbols=("AAPL",), pool=("KO",))
    assert "scan" in held.orders
    assert not [o for o in held.orders["scan"] if o["weight"] > 0]


def test_no_shortlist_means_no_scan_arm(db, monkeypatch):
    result = record(db, monkeypatch, dates("2026-02-02", 1)[0], FakeProvider(),
                    [BUILTINS["champion"]])
    assert "scan" not in result.orders


def test_waits_a_few_hours_for_the_scan_then_goes_on(tmp_path):
    (tmp_path / "shortlist").mkdir()
    (tmp_path / "shortlist" / "latest.json").write_text(
        '{"session": "2026-02-27", "status": "ok", "shortlist": []}', encoding="utf-8")
    close = CAL.session_at(datetime(2026, 3, 2, 17, tzinfo=UTC)).close
    with pytest.raises(recorder.NotRecordedError, match="waiting for the market scan"):
        recorder.read_shortlist(tmp_path, CAL, close + timedelta(hours=1))
    assert recorder.read_shortlist(tmp_path, CAL, close + timedelta(hours=4)) == []
    assert recorder.read_shortlist(tmp_path / "none", CAL, close + timedelta(hours=1)) == []


def test_report_answers_in_plain_words(db, monkeypatch):
    provider = FakeProvider()
    tsmom = Candidate("champion", strategies=BUILTINS["tsmom_12_1"].strategies)
    days = dates("2026-01-05", 46)
    for i, d in enumerate(days):
        record(db, monkeypatch, d, provider, [tsmom], symbols=("AAPL", "MSFT", "NVDA"),
               trend=arms.TrendRule(), pool=arms.POOL)
        if i == 4:
            early = report.markdown(report.build(db, CAL))
            assert "Too early to say" in early
    rep = report.build(db, CAL)
    assert [y.label.split()[0] for y in rep.yardsticks] == [
        "an", "holding", "random", "leaving"]
    assert rep.yardsticks[2].beat[1] == arms.PICKERS
    text_ = report.markdown(rep)
    assert "## Is the engine ahead?" in text_ and "random pickers" in text_


def test_a_pending_sell_still_gets_bars_to_fill_on():
    book = Book(accounts={"scan": Account(holdings={"NVDA": 0.5}, pending={"NVDA": 0.0})})
    assert recorder._open_symbols(book, ["scan"]) == {"NVDA"}


def test_a_failed_fetch_does_not_lose_that_days_move(db, monkeypatch):
    provider = FakeProvider()
    d1, d2, d3 = dates("2026-03-02", 3)
    record(db, monkeypatch, d1, provider, pool=("KO",))
    frame = provider.frames["KO"]
    provider.frames["KO"] = frame[frame.index.date != d2]     # no bar for d2 that evening
    record(db, monkeypatch, d2, provider, pool=("KO",))
    provider.frames["KO"] = frame
    record(db, monkeypatch, d3, provider, pool=("KO",))
    (row,) = recorder.load_records(db)[-1].bars["KO"]
    assert row[0] == d3.isoformat()
    assert row[1] == round(float(frame["close"][frame.index.date == d1].iloc[0]), 6)


# ── pounds ────────────────────────────────────────────────────
class PoundProvider(FakeProvider):
    """A pound that falls 1% a day in 2026, so the exchange rate dominates."""

    def get_bars(self, symbol, timeframe=None, start=None, end=None, limit=None):
        if symbol == recorder.FX and symbol not in self.frames:
            gone = np.cumsum([d.year >= 2026 for d in DAYS])
            close = 1.3 * 0.99 ** gone
            self.frames[symbol] = pd.DataFrame(
                {"open": close, "high": close, "low": close, "close": close, "volume": 0.0},
                index=pd.DatetimeIndex(DAYS))
        return super().get_bars(symbol, timeframe, start, end, limit)


def test_report_compares_in_pounds(db, monkeypatch):
    tsmom = Candidate("champion", strategies=BUILTINS["tsmom_12_1"].strategies)
    provider, days = PoundProvider(), dates("2026-01-05", 25)
    monkeypatch.setenv("TRADING_UK_BANK_RATE", "3.65")
    for d in days:
        record(db, monkeypatch, d, provider, [tsmom])
    rows = recorder.load_records(db)
    assert rows[0].uk_rate == pytest.approx(0.0365)
    fx = provider.frames[recorder.FX]["close"]
    assert rows[0].gbpusd == pytest.approx(float(fx[fx.index.date == days[0]].iloc[0]))
    rep = report.build(db, CAL)
    cash, fund = rep.pounds
    assert "Bank Rate" in cash.label and "same worst drop" in fund.label
    # A falling pound lifts a dollar account measured in pounds.
    dollars = dict(replay(rows, CAL).accounts["champion"].curve)[days[-1]] - 1
    assert cash.engine > dollars + 0.2
    assert 0 < cash.other < 0.01
    assert "## In pounds" in report.markdown(rep)


def test_a_missing_pound_rate_keeps_the_row_and_claims_nothing(db, monkeypatch):
    tsmom = Candidate("champion", strategies=BUILTINS["tsmom_12_1"].strategies)
    for d in dates("2026-01-05", 3):
        record(db, monkeypatch, d, FakeProvider(), [tsmom])   # "rate" near 100: refused
    assert [r.gbpusd for r in recorder.load_records(db)] == [None] * 3
    rep = report.build(db, CAL)
    assert rep.pounds == [] and "## In pounds" not in report.markdown(rep)


# ── lists on trial ────────────────────────────────────────────

def test_trial_list_changes_nothing_in_the_record_and_stores_no_prices(db, monkeypatch,
                                                                       tmp_path):
    plain = create_engine(f"sqlite:///{tmp_path / 'plain.db'}")
    tsmom = [Candidate("champion", strategies=BUILTINS["tsmom_12_1"].strategies)]
    funds = ("MSFT", "NVDA")
    for d in dates("2026-02-02", 6):
        record(plain, monkeypatch, d, FakeProvider(), tsmom)
        result = record(db, monkeypatch, d, FakeProvider(), tsmom, spread=funds)
    with_trial, without = recorder.load_records(db), recorder.load_records(plain)
    assert [(r.arms, r.bars) for r in with_trial] == [(r.arms, r.bars) for r in without]
    assert "NVDA" not in with_trial[-1].bars
    entry = result.trials["spread"]
    assert entry["weights"], "the trial never held anything on a rising tape"
    assert set(entry["weights"]) <= set(funds)
    assert entry["since"] == with_trial[0].asof.isoformat()
    assert all(set(o) == {"symbol", "side", "status"} for o in entry["sent"])
    total = 1.0
    for rec in with_trial:
        total *= 1 + rec.trials["spread"]["day"]
    assert entry["total"] == pytest.approx(total - 1, abs=1e-6)
    lines = report.trial_lines(with_trial, replay(with_trial, CAL))
    assert len(lines) == 1 and "6 days recorded" in lines[0] and "Champion" in lines[0]


def test_a_trial_without_prices_does_not_lose_the_day(db, monkeypatch):
    provider = FakeProvider()
    provider.frames["GONE"] = pd.DataFrame(
        columns=["open", "high", "low", "close", "volume"], index=pd.DatetimeIndex([], tz="UTC"))
    result = record(db, monkeypatch, dates("2026-02-02", 1)[0], provider,
                    [BUILTINS["champion"]], spread=("MSFT", "GONE"))
    assert result.trials == {} and "champion" in result.orders
    assert recorder.load_records(db)[0].trials == {}


# ── the VIX pair on trial ─────────────────────────────────────

def _vix(path) -> pd.DataFrame:
    close = np.asarray(path, dtype=float)
    return pd.DataFrame({"open": close, "high": close, "low": close, "close": close,
                         "volume": 0.0}, index=pd.DatetimeIndex(DAYS))


def test_calm_means_below_its_own_20_day_average():
    close = [20.0] * 20 + [19.0, 25.0, 25.0]
    frame = _vix(close + [25.0] * (len(DAYS) - len(close)))
    tape = {"X": frame}
    calm = recorder.calm_days(frame.drop(frame.index[21]), tape)
    days = [d.date() for d in DAYS[:23]]
    assert not calm[days[18]] and not calm[days[19]]   # too little history, then level
    assert calm[days[20]]
    assert calm[days[21]]                              # no reading: the last one stands
    assert not calm[days[22]]


def test_vix_pair_holds_back_only_the_gated_list_and_stores_no_prices(db, monkeypatch,
                                                                      tmp_path):
    plain = create_engine(f"sqlite:///{tmp_path / 'plain.db'}")
    tsmom = [Candidate("champion", strategies=BUILTINS["tsmom_12_1"].strategies)]
    provider = FakeProvider()
    provider.frames["^VIX"] = _vix(np.linspace(10, 30, len(DAYS)))     # always rising
    for d in dates("2026-02-02", 4):
        record(plain, monkeypatch, d, FakeProvider(), tsmom)
        result = record(db, monkeypatch, d, provider, tsmom, wide=("MSFT", "NVDA"))
    with_pair, without = recorder.load_records(db), recorder.load_records(plain)
    assert [(r.arms, r.bars) for r in with_pair] == [(r.arms, r.bars) for r in without]
    open_, gated = result.trials["wide"], result.trials["wide_calm"]
    assert open_["weights"] and gated["weights"] == {} and gated["total"] == 0
    assert gated["calm"] is False and "^VIX" not in gated["symbols"]
    lines = report.trial_lines(with_pair, replay(with_pair, CAL))
    assert "Too early to judge" in lines[-1] and "3 of 252 paired days" in lines[-1]


def test_vix_pair_matches_the_plain_list_when_the_vix_only_falls(db, monkeypatch):
    provider = FakeProvider()
    provider.frames["^VIX"] = _vix(np.linspace(30, 10, len(DAYS)))
    tsmom = [Candidate("champion", strategies=BUILTINS["tsmom_12_1"].strategies)]
    for d in dates("2026-02-02", 3):
        result = record(db, monkeypatch, d, provider, tsmom, wide=("MSFT", "NVDA"))
    open_, gated = result.trials["wide"], result.trials["wide_calm"]
    assert open_["weights"] == gated["weights"] and open_["total"] == gated["total"]
    assert gated["calm"] is True


@pytest.mark.parametrize("fault", ["stale", "early"])
def test_vix_pair_is_refused_without_a_settled_reading(db, monkeypatch, fault):
    day = dates("2026-02-02", 1)[0]
    provider = FakeProvider()
    frame = _vix(np.linspace(30, 10, len(DAYS)))
    provider.frames["^VIX"] = frame[frame.index.date < day] if fault == "stale" else frame
    now = CAL.session_on(day).close + timedelta(minutes=40) if fault == "early" else None
    result = record(db, monkeypatch, day, provider, [BUILTINS["champion"]], now=now,
                    wide=("MSFT", "NVDA"))
    assert result.trials == {} and "champion" in result.orders


# ── trials must never cost a day ──────────────────────────────

class TrialFault(FakeProvider):
    """Misbehaves only for the symbol ``BAD``, and notes whether the day was saved."""

    def __init__(self, db, fault: str) -> None:
        super().__init__()
        self.db, self.fault, self.saved_first = db, fault, None
        self.release = threading.Event()

    def get_bars(self, symbol, *args, **kwargs):
        if symbol != "BAD" or self.fault == "none":
            return super().get_bars(symbol, *args, **kwargs)
        self.saved_first = bool(recorder.load_records(self.db))
        if self.fault == "hang":
            self.release.wait(30)
        if self.fault == "crash":
            raise RuntimeError("vendor fell over")
        df = super().get_bars(symbol, *args, **kwargs).copy()
        df.iloc[-1, df.columns.get_loc("close")] = np.nan      # half a bar
        return df


@pytest.mark.parametrize("fault", ["hang", "crash", "partial"])
def test_the_day_is_saved_first_and_a_broken_trial_is_noted_then_filled(db, monkeypatch, fault):
    monkeypatch.setattr(recorder, "SPREAD_LIMIT", 1.0)
    day = dates("2026-02-02", 1)[0]
    provider = TrialFault(db, fault)
    champion = [BUILTINS["champion"]]
    result = record(db, monkeypatch, day, provider, champion, spread=("MSFT", "BAD"))
    provider.release.set()
    assert provider.saved_first and result.trials == {} and "champion" in result.orders
    failed = funding_store.FundingStore(db).audit_entries(action_prefix=recorder.TRIAL_ACTION)
    assert [(e["result"], e["detail"]["trial"]) for e in failed] == [("failed", "spread")]

    provider.fault = "none"                                    # the next try
    with pytest.raises(recorder.NotRecordedError, match="already recorded; added spread"):
        record(db, monkeypatch, day, provider, champion, spread=("MSFT", "BAD"),
               now=evening(day) + timedelta(hours=8))
    rows = recorder.load_records(db)
    assert len(rows) == 1 and rows[0].trials["spread"]["since"] == day.isoformat()
    with pytest.raises(recorder.NotRecordedError, match="already recorded$"):
        record(db, monkeypatch, day, provider, champion, spread=("MSFT", "BAD"),
               now=evening(day) + timedelta(hours=9))


def test_no_trial_is_added_once_the_next_session_has_opened(db, monkeypatch):
    day = dates("2026-02-02", 1)[0]
    champion = [BUILTINS["champion"]]
    record(db, monkeypatch, day, FakeProvider(), champion)
    with pytest.raises(recorder.NotRecordedError, match="already recorded$"):
        record(db, monkeypatch, day, FakeProvider(), champion, spread=("MSFT",),
               now=next_open(CAL, day) + timedelta(minutes=1))
    assert recorder.load_records(db)[0].trials == {}


def test_a_lost_day_is_named_by_the_next_record(db, monkeypatch):
    d1, _, d3 = dates("2026-03-02", 3)
    with pytest.raises(recorder.NotRecordedError, match="this day is lost"):
        record(db, monkeypatch, d1, FakeProvider(), now=next_open(CAL, d1) + timedelta(minutes=1))
    assert record(db, monkeypatch, d1, FakeProvider()).lost == ()
    assert record(db, monkeypatch, d3, FakeProvider()).lost == (dates("2026-03-03", 1)[0],)


# ── interest on idle cash ─────────────────────────────────────

def _champion_and_bills(weights, bill=1.0002, move=1.01):
    """A champion holding X at ``weights`` beside a T-bill account, one record a day."""
    days = dates("2026-03-02", len(weights))
    out = []
    for i, (day, weight) in enumerate(zip(days, weights, strict=True)):
        orders = [{"symbol": "X", "weight": weight}] if i == 0 or weight != weights[i - 1] else []
        x, b = 100 * move ** i, 100 * bill ** i
        out.append(DayRecord(day, evening(day), {
            "champion": {"cost_bps": 7.0, "orders": orders},
            "tbill": {"cost_bps": 2.0, "orders": [{"symbol": "SGOV", "weight": 1.0}] if not i else []},
        }, {"X": [[day.isoformat(), x / move, x / move, x]],
            "SGOV": [[day.isoformat(), b / bill, b / bill, b]]}))
    return out


def test_idle_cash_interest_matches_the_paper_accounts_own_sweep():
    from trading_ai.brokers.paper import PaperBroker
    from trading_ai.portfolio.cash_sweep import CashSweep

    n = 60
    idle = report.idle_cash(replay(_champion_and_bills([0.0] * n), CAL))
    broker = PaperBroker(initial_capital=100_000.0)
    broker.connect()
    fund = pd.Series([100 * 1.0002 ** i for i in range(n)],
                     index=pd.DatetimeIndex(dates("2026-03-02", n)))
    today = [0]
    sweep = CashSweep(broker, lambda: fund.iloc[:today[0] + 1])
    for i in range(n):
        today[0] = i
        sweep.accrue()
    assert idle.trading == 0.0
    # The sweep leaves its own interest out until it adds up to half a percent.
    assert idle.together == pytest.approx(broker.get_account().equity / 100_000 - 1, rel=0.01)


def test_invested_money_earns_no_interest_and_trading_is_left_alone():
    records = _champion_and_bills([0.0] * 10 + [0.6] * 10)
    book = replay(records, CAL)
    idle = report.idle_cash(book)
    assert idle.trading == pytest.approx(book.accounts["champion"].equity - 1)
    assert 0 < idle.interest < idle.tbills
    assert 0.35 < idle.idle < 0.95
    full = report.idle_cash(replay(_champion_and_bills([1.0] * 20), CAL))
    assert full.idle == 0.0 and full.interest <= 0      # only the cost of leaving the fund


def test_report_keeps_interest_apart_from_every_score(db, monkeypatch):
    provider = FakeProvider()
    for d in dates("2026-01-05", 45):
        record(db, monkeypatch, d, provider, [BUILTINS["champion"]])
    rep = report.build(db, CAL)
    champion = next(s for s in rep.scores if s.name == "champion")
    text_ = report.markdown(rep)
    assert "## With interest on idle cash" in text_
    assert rep.idle.trading == pytest.approx(champion.total_return)
    monkeypatch.setattr(report, "idle_cash", lambda book: None)
    without = report.build(db, CAL)
    assert "## With interest" not in report.markdown(without)
    assert without.scores == rep.scores and without.yardsticks == rep.yardsticks
    assert without.pounds == rep.pounds


def test_comparisons_pay_interest_on_both_sides():
    """An engine that never trades is level with T-bills but for the part kept back."""
    records = [replace(r, gbpusd=1.25, uk_rate=0.0) for r in _champion_and_bills([0.0] * 60)]
    book = replay(records, CAL)
    usd = report.dollar_yardstick(book)
    assert usd.engine == pytest.approx(0.95 * usd.other, rel=0.02)
    book.accounts["spy"] = book.accounts["tbill"]            # any fund will do here
    cash, _ = report.pound_yardsticks(records, book)
    assert cash.engine == pytest.approx(usd.engine)          # a steady pound changes nothing
    in_bills = next(y for y in report.yardsticks(records, book, CAL) if "T-bills" in y.label)
    assert in_bills.engine == pytest.approx(usd.engine)
    del book.accounts["tbill"]
    assert report.with_interest(book).abs().max() == 0.0     # no fund on record: nothing added
    assert report.dollar_yardstick(book) is None


def test_a_curve_cut_to_its_newest_days_pays_the_same_interest():
    book = replay(_champion_and_bills([0.6] * 15 + [0.0] * 15), CAL)
    whole = report.with_interest(book)
    for name, acct in book.accounts.items():                 # as the real-money proof does
        book.accounts[name] = replace(acct, curve=acct.curve[12:])
    pd.testing.assert_series_equal(report.with_interest(book), whole.iloc[12:])


def test_a_fund_move_too_big_to_be_real_pays_nothing():
    book = replay(_champion_and_bills([0.0] * 20, bill=1.01), CAL)

    assert report.with_interest(book).max() <= 0.0
    crash = replay(_champion_and_bills([0.0] * 20, bill=0.98), CAL)
    assert report.dollar_yardstick(crash).other == 0.0       # nor makes T-bills easy to beat


def test_no_interest_line_before_there_is_a_day_to_pay():
    assert report.idle_cash(replay(_champion_and_bills([0.0]), CAL)) is None
