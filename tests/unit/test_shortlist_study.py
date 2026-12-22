"""The study's fast filter must agree with the live scan's, day by day."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from trading_ai.universe import scan

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


@pytest.fixture(scope="module")
def study():
    spec = importlib.util.spec_from_file_location("shortlist_study", SCRIPTS / "shortlist_study.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["shortlist_study"] = module
    spec.loader.exec_module(module)
    return module


def test_rolling_metrics_match_the_scan_and_use_no_later_bar(study):
    rng = np.random.default_rng(1)
    index = pd.bdate_range("2006-01-02", periods=320, tz="UTC")
    close = 50 * np.exp(np.cumsum(rng.normal(0, 0.02, len(index))))
    bars = pd.DataFrame({"close": close, "volume": rng.uniform(1e5, 1e6, len(index))}, index=index)

    fast = study.rolling_metrics(bars)
    for i in (5, 70, 251, 319):
        live = scan.metrics(bars.iloc[:i + 1])
        for key in ("price", "dollar_volume", "history", "volatility"):
            assert fast[key].iloc[i] == pytest.approx(live[key]), (key, i)

    passed = study.passing_volume(bars)
    assert passed and min(passed) >= index[scan.Filters().min_history - 1]
