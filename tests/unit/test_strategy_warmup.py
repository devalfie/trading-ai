"""
Warm-up and repeat checks for every registered strategy.

The live loop hands a strategy the last few hundred bars; a backtest may hand it
years. If the answer depends on how much history was loaded, the backtest is
not testing what trades. A strategy added to the registry is checked here
automatically.
"""

from __future__ import annotations

from typing import Any

import pandas as pd
import pytest

from tests.conftest import make_ohlcv
from trading_ai.core.models import TimeFrame
from trading_ai.strategies.base import Strategy, StrategyContext
from trading_ai.strategies.registry import StrategySpec, default_registry

LIVE_BARS = 400          # what the live loop loads (runtime.service.ENGINE_BARS)
BARS = 900
REGISTRY = default_registry()
# Share of bars whose conviction or levels may differ by more than 1% (the
# direction may never differ). The composite uses a 200-bar average that is
# still settling after 300 bars, so now and then its score moves.
NUMBERS_MAY_DIFFER = {"composite": 0.05}


def _build(kind: str) -> Strategy:
    return REGISTRY.build(StrategySpec(id=kind, kind=kind), "AAA")


def _decide(kind: str, df: pd.DataFrame) -> list[tuple[Any, ...]]:
    # A fresh instance each time: only the bars may influence the answer.
    ctx = StrategyContext(symbol="AAA", bars={TimeFrame.D1: df}, primary=TimeFrame.D1,
                          now=df.index[-1].to_pydatetime())
    return [(i.direction, i.conviction, i.stop, i.target) for i in _build(kind).on_bars(ctx)]


def _close(a: tuple[Any, ...], b: tuple[Any, ...]) -> bool:
    """Same conviction, stop and target within 1% (a CLOSE has no stop or target)."""
    return all((x is None and y is None) if x is None or y is None
               else x == pytest.approx(y, rel=0.01) for x, y in zip(a[1:], b[1:], strict=True))


def _tapes() -> list[pd.DataFrame]:
    return [make_ohlcv(BARS, trend=trend, volatility=0.018, seed=seed)
            for seed, trend in ((1, 0.001), (2, -0.001), (3, 0.0))]


@pytest.mark.parametrize("kind", REGISTRY.kinds)
def test_declared_warmup_fits_in_what_live_loads(kind: str) -> None:
    assert _build(kind).warmup_bars <= LIVE_BARS


@pytest.mark.parametrize("kind", REGISTRY.kinds)
def test_answer_does_not_depend_on_how_much_history_is_loaded(kind: str) -> None:
    directions: list[str] = []
    numbers: list[str] = []
    compared = spoke = 0
    for n, df in enumerate(_tapes()):
        for end in range(LIVE_BARS + 50, BARS + 1, 9):
            short = _decide(kind, df.iloc[end - LIVE_BARS:end])
            full = _decide(kind, df.iloc[:end])
            compared += 1
            spoke += bool(full)
            report = f"tape {n} bar {end}: {short} != {full}"
            if [x[0] for x in short] != [x[0] for x in full]:
                directions.append(report)
            elif any(not _close(x, y) for x, y in zip(short, full, strict=True)):
                numbers.append(report)
    assert spoke, f"{kind} never said anything, so nothing was tested"
    assert not directions, f"{len(directions)} of {compared} differ: {directions[:3]}"
    allowed = NUMBERS_MAY_DIFFER.get(kind, 0.0) * compared
    assert len(numbers) <= allowed, f"{len(numbers)} of {compared} differ: {numbers[:3]}"
