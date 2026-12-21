"""Shadow champion/challenger and PSI drift (trading_ai.mlops)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine

from trading_ai.core.models import SignalDirection
from trading_ai.mlops.drift import drift_level, psi
from trading_ai.mlops.shadow import (
    CHAMPION,
    ShadowRecorder,
    compare,
    strategy_returns,
    summary_line,
)


def test_psi_zero_for_same_distribution_and_large_for_a_shift():
    rng = np.random.default_rng(0)
    ref = rng.normal(0, 1, 5000)
    assert psi(ref, rng.normal(0, 1, 5000)) < 0.02
    shifted = psi(ref, rng.normal(1.0, 1, 5000))
    assert shifted > 0.25 and drift_level(shifted) == "drift"
    assert drift_level(0.15) == "watch" and drift_level(0.01) == "stable"
    assert psi([1.0] * 3, [2.0]) == 0.0          # too little reference data


class _Sig:
    def __init__(self, direction: str, confidence: float = 0.6):
        self.direction = SignalDirection(direction)
        self.confidence = confidence


class _Gen:
    """Challenger that is always long (or raises, to test isolation)."""

    def __init__(self, direction: str | None = "long", boom: bool = False):
        self.direction, self.boom = direction, boom

    def generate(self, df_primary):
        if self.boom:
            raise RuntimeError("boom")
        return _Sig(self.direction) if self.direction else None


def _bars(n: int, drift: float, start: datetime) -> pd.DataFrame:
    idx = pd.date_range(start, periods=n, freq="D", tz="UTC")
    close = 100 * (1 + drift) ** np.arange(n)
    return pd.DataFrame({"open": close, "high": close, "low": close, "close": close,
                         "volume": 1.0}, index=idx)


@pytest.fixture
def recorder(tmp_path):
    return ShadowRecorder({"always_long": lambda s: _Gen("long"),
                           "broken": lambda s: _Gen(boom=True)},
                          engine=create_engine(f"sqlite:///{tmp_path / 's.db'}"))


def test_observe_records_champion_and_challengers_and_survives_errors(recorder):
    df = _bars(5, 0.01, datetime(2026, 1, 1, tzinfo=UTC))
    recorder.observe("X", df, champion_signal=_Sig("short"))
    rows = recorder.frame()
    assert set(rows["strategy"]) == {CHAMPION, "always_long"}      # broken one skipped
    champ = rows[rows["strategy"] == CHAMPION].iloc[0]
    assert champ["position"] == -1 and champ["close"] == pytest.approx(df["close"].iloc[-1])
    recorder.observe("X", df.iloc[:0])                               # empty: no-op


def test_strategy_returns_charge_costs_and_follow_the_signal():
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    rows = [{"strategy": "s", "symbol": "X", "bar_time": t0 + timedelta(days=i),
             "position": 1 if i == 0 else 0, "confidence": 0.6, "close": 100 * 1.01 ** i}
            for i in range(10)]
    r = strategy_returns(pd.DataFrame(rows), cost_bps=10, hold_bars=3)["s"]
    assert r.iloc[0] == pytest.approx(0.01 - 0.001)    # held 1st bar, paid entry cost
    assert r.iloc[2] == pytest.approx(0.01)            # still held (3-bar hold)
    assert r.iloc[3] == pytest.approx(-0.001)          # flat again, paid exit cost
    assert r.iloc[5:].abs().sum() == 0


def test_compare_recommends_review_when_challenger_clearly_wins(recorder):
    start = datetime(2026, 1, 1, tzinfo=UTC)
    df = _bars(60, 0.01, start)
    for i in range(1, 61):
        recorder.observe("X", df.iloc[:i], champion_signal=_Sig("short"))  # wrong way
    rep = compare(recorder, window_days=40, reference_days=30,
                  now=start + timedelta(days=60), min_bars=10)
    names = [s.strategy for s in rep.scores]
    assert names[0] == "always_long" and CHAMPION in names
    assert rep.recommendation and "always_long" in rep.recommendation
    line = summary_line(rep)
    assert line.startswith("Shadow check") and "always_long" in line
    assert rep.to_dict()["scores"][0]["strategy"] == "always_long"


def test_compare_with_no_data(recorder):
    rep = compare(recorder)
    assert rep.scores == [] and "no shadow signals" in summary_line(rep)


def test_nightly_shadow_check_records_a_shadow_row(recorder):
    from trading_ai.notify.base import MemoryNotifier
    from trading_ai.research.nightly import run_shadow_check
    from trading_ai.research.store import ResearchStore

    start = datetime(2026, 1, 1, tzinfo=UTC)
    df = _bars(40, 0.01, start)
    for i in range(1, 41):
        recorder.observe("X", df.iloc[:i], champion_signal=_Sig("long"))
    store = ResearchStore(engine=recorder.engine)
    note = MemoryNotifier()
    rep = run_shadow_check(recorder, store=store, notifier=note, now=start + timedelta(days=40))
    assert rep is not None and note.alerts[0].message == rep["summary"]
    row = store.latest(kind="shadow")[0]
    assert row["summary"] == rep["summary"] and row["best_strategy"] in (CHAMPION, "always_long")
    assert run_shadow_check(ShadowRecorder({}, engine=create_engine("sqlite://"))) is None
