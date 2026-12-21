"""scripts/benchmark.py: fixed windows, comparison table and merge verdict (no network)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pandas as pd
import pytest

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "benchmark.py"
_spec = importlib.util.spec_from_file_location("trading_benchmark", _PATH)
assert _spec and _spec.loader
bench = importlib.util.module_from_spec(_spec)
sys.modules["trading_benchmark"] = bench
_spec.loader.exec_module(bench)


def _doc(sha: str, **sharpe_dd: tuple[float, float]) -> dict:
    return {"git_sha": sha, "windows": {
        name: {"sharpe": s, "cagr": 0.01, "max_drawdown": dd, "closed_trades": 10,
               "profit_factor": 1.2} for name, (s, dd) in sharpe_dd.items()}}


def test_windows_are_fixed_and_ordered() -> None:
    # Changing these silently would make every stored score incomparable.
    assert [(w.name, w.start, w.end) for w in bench.WINDOWS] == [
        ("TUNE", "2001-03-13", "2008-12-31"),
        ("HOLDOUT", "2009-01-01", "2013-02-28"),
        ("HOLDOUT2", "2013-03-01", "2017-11-10"),
    ]
    assert all(len(w.sha256) == 64 for w in bench.WHEELS.values())


def test_verdict_applies_the_merge_rule() -> None:
    base = _doc("a" * 40, HOLDOUT=(0.60, -0.020), HOLDOUT2=(0.20, -0.010))
    better = _doc("b" * 40, HOLDOUT=(0.70, -0.019), HOLDOUT2=(0.10, -0.010))
    out = bench.verdict(better, base).splitlines()
    assert out[0].startswith("HOLDOUT: PASS")
    assert out[1].startswith("HOLDOUT2: FAIL")      # lower Sharpe
    worse_dd = _doc("c" * 40, HOLDOUT=(0.70, -0.021))  # any deeper drawdown fails
    assert bench.verdict(worse_dd, base).startswith("HOLDOUT: FAIL")


def test_table_lists_baseline_then_run_per_window() -> None:
    base = _doc("a" * 40, TUNE=(0.3, -0.05), HOLDOUT=(0.6, -0.02))
    cur = _doc("b" * 40, TUNE=(0.4, -0.04), HOLDOUT=(0.5, -0.02))
    lines = bench.table(cur, base).splitlines()
    assert lines[2].startswith("| TUNE | main aaaaaaa | 0.30")
    assert lines[3].startswith("| TUNE | this bbbbbbb | 0.40")
    assert lines[5].startswith("| HOLDOUT | this bbbbbbb | 0.50")
    assert len(bench.table(cur, None).splitlines()) == 4


def test_bars_adjusts_and_parses_us_dates() -> None:
    raw = pd.DataFrame({"Date": ["1/4/1999", "1/5/1999"], "Open": [10.0, 20.0],
                        "High": [10.0, 20.0], "Low": [10.0, 20.0], "Close": [10.0, 20.0],
                        "Adj Close": [5.0, 20.0], "Volume": [100.0, 100.0]})
    from trading_ai.research.arena.data import bars
    df = bars(raw, "date", "%m/%d/%Y")
    assert str(df.index[0].date()) == "1999-01-04" and str(df.index.tz) == "UTC"
    assert df["close"].tolist() == pytest.approx([5.0, 20.0])
    assert df["volume"].iloc[0] == pytest.approx(200.0)


def test_ledger_label_never_poses_as_main() -> None:
    doc = {"git_sha": "a" * 40, "dirty": False, "env": {}, "branch": "claude/x"}
    assert bench.ledger_label(doc, main_sha="a" * 40) == "main"
    assert bench.ledger_label(doc, main_sha="b" * 40) == "claude/x@aaaaaaa"
    dirty = {**doc, "dirty": True, "env": {"TRADING_EXIT_TRAILING_PCT": "0.1"}}
    assert bench.ledger_label(dirty, main_sha="a" * 40) == (
        "claude/x@aaaaaaa* TRADING_EXIT_TRAILING_PCT=0.1")
