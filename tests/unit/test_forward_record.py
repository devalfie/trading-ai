"""The forward record: written before outcomes, tamper evident, scored from itself."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine, text

import trading_ai.funding.store as funding_store
from trading_ai.research.arena.candidates import BUILTINS
from trading_ai.research.forward import arms, recorder, report
from trading_ai.research.forward.book import DayRecord, next_open, replay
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


def record(db, monkeypatch, day: date, provider, candidates=(), now=None, symbols=("AAPL",)):
    now = now or evening(day)
    monkeypatch.setattr(funding_store, "_now", lambda: now)
    return recorder.record_day(db, provider, symbols, candidates, arms.benchmarks(),
                               calendar=CAL, now=now)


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
