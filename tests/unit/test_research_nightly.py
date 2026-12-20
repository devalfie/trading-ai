"""Nightly study pipeline: snapshots, tournament, report, DB row, phone summary."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pandas as pd
import pytest
from sqlalchemy import create_engine

from tests.conftest import make_ohlcv
from trading_ai.notify.base import MemoryNotifier
from trading_ai.research.nightly import run_nightly, summary_line
from trading_ai.research.snapshots import BarSnapshotStore, frame_hash
from trading_ai.research.store import ResearchStore
from trading_ai.research.tournament import Score, TournamentResult


def test_frame_hash_is_stable_and_content_sensitive():
    df = make_ohlcv(50, seed=1)
    assert frame_hash(df) == frame_hash(df.copy())
    naive = df.tz_localize(None)
    assert frame_hash(naive) == frame_hash(df)          # naive = UTC
    bumped = df.copy()
    bumped.iloc[10, bumped.columns.get_loc("close")] += 0.01
    assert frame_hash(bumped) != frame_hash(df)


def test_snapshot_store_round_trip_and_corruption(tmp_path):
    store = BarSnapshotStore(tmp_path)
    df = make_ohlcv(60, seed=2)
    ref = store.save("BTC/USD", "1d", df, source="test")
    assert store.save("BTC/USD", "1d", df).sha256 == ref.sha256     # idempotent
    back = store.load("BTC/USD", "1d", ref.sha256)
    assert frame_hash(back) == ref.sha256
    path = tmp_path / "BTC-USD" / "1d" / f"{ref.short}.parquet"
    other = make_ohlcv(60, seed=3)[["open", "high", "low", "close", "volume"]]
    other.to_parquet(path)
    with pytest.raises(ValueError, match="corrupt"):
        store.load("BTC/USD", "1d", ref.sha256)


def _result(best: str = "ma_cross_20_50", dsr: float = 0.5) -> TournamentResult:
    return TournamentResult(split="2021-01-01", symbols=["A", "B"], n_trials=3,
                            is_threshold_sharpes={"0.15": 0.2}, picked_threshold=0.15,
                            scores=[Score(best, 0.02, 1.1, dsr, -0.01, 7),
                                    Score("composite_0.15_is_pick", 0.01, 0.4, 0.2, -0.02, 30)],
                            buy_hold=0.3)


def test_summary_line_flags_synthetic_leader_change_and_promotion():
    prev = {"tournament": {"scores": [{"name": "tsmom_12_1"}]}}
    line = summary_line(_result(dsr=0.97), "synthetic", prev)
    assert "best ma_cross_20_50 Sharpe 1.10" in line
    assert "composite 0.40" in line
    assert "leader changed from tsmom_12_1" in line
    assert "review for promotion" in line
    assert "not evidence" in line
    assert "not evidence" not in summary_line(_result(), "alpaca", None)


class _Provider:
    def __init__(self):
        self.frames = {s: make_ohlcv(420, seed=i + 5, volatility=0.02)
                       for i, s in enumerate(["AAA", "BBB"])}

    def get_bars(self, symbol, timeframe, start=None, end=None):
        return self.frames.get(symbol, pd.DataFrame())


def test_run_nightly_writes_report_row_and_summary(tmp_path):
    notifier = MemoryNotifier()
    store = ResearchStore(engine=create_engine(f"sqlite:///{tmp_path / 'r.db'}"))
    report = run_nightly(
        _Provider(), ["AAA", "BBB", "MISSING"], out_dir=tmp_path / "out",
        snapshot_root=tmp_path / "snap", source="synthetic", notifier=notifier, store=store,
        now=datetime(2026, 12, 20, 3, 0, tzinfo=UTC),
        thresholds=(0.15,), baselines={"ma_cross_20_50": {"kind": "ma_cross",
                                                          "params": {"fast": 20, "slow": 50}}},
        warmup=200, oos_frac=0.4,
    )
    saved = json.loads((tmp_path / "out" / "2026-12-20.json").read_text())
    assert saved["summary"] == report["summary"]
    assert set(saved["snapshots"]) == {"AAA", "BBB"}
    assert len(saved["snapshots"]["AAA"]["sha256"]) == 64
    assert {s["name"] for s in saved["tournament"]["scores"]} == {
        "composite_0.15_is_pick", "ma_cross_20_50"}
    assert notifier.alerts and notifier.alerts[0].message == report["summary"]
    rows = store.latest()
    assert len(rows) == 1 and rows[0]["run_date"] == "2026-12-20"
    assert rows[0]["source"] == "synthetic" and rows[0]["summary"] == report["summary"]
