"""
The backtest is the project's scoreboard ("use the backtesting as the matrix"),
so it must not lie. These tests run the same replay the benchmark uses
(``scripts/backtest_report.run``: SimRunner → TradingService.run_cycle → the
live DecisionEngine, next-open fills, 5 bps commission + 2 bps slippage) and check:

* **Determinism**: the same tape twice gives identical orders and equity.
* **No look-ahead**: changing every price after day k (keeping day k's open,
  where orders decided on day k-1 fill) changes nothing before day k.
* **Fills at the next open**: every fill is the next bar's open, moved 2 bps
  against the trader, never the bar the decision was made on.
* **Cost accounting**: commission is 5 bps of each fill's notional, and the
  final equity equals cash flows of every fill minus commission plus open
  positions at the last close.
"""

from __future__ import annotations

import os
from typing import Any

import numpy as np
import pandas as pd
import pytest

from scripts.backtest_report import run as replay
from tests.conftest import make_ohlcv
from trading_ai.research.tournament import BASELINES, LIVE_THRESHOLD
from trading_ai.sim import FixedSlippage, SimRunner
from trading_ai.sim.runner import OrderRecord
from trading_ai.strategies.registry import StrategySpec

CAPITAL = 100_000.0
COMMISSION_BPS = 5.0
SLIPPAGE_BPS = 2.0
WARMUP = 210
LIVE = StrategySpec(id="composite", kind="composite",
                    params={"min_composite_score": LIVE_THRESHOLD})


def _tape(seed: int = 3, n: int = 400) -> dict[str, pd.DataFrame]:
    tape = {}
    for i, sym in enumerate(("AAA", "BBB", "CCC")):
        df = make_ohlcv(n_bars=n, start_price=50.0 + 30 * i, trend=0.0004 * (1 - i),
                        volatility=0.02, seed=seed + i)
        df.index = pd.bdate_range("2015-01-02", periods=n, tz="UTC")
        tape[sym] = df
    return tape


def _specs() -> list[StrategySpec]:
    """The live composite; with TRADING_E2E_FULL_BACKTEST=1 (check.sh --full) also a baseline."""
    out = [LIVE]
    if os.environ.get("TRADING_E2E_FULL_BACKTEST", "") != "1":
        return out
    name, d = next(iter(BASELINES.items()))
    out.append(StrategySpec(id=name, kind=d["kind"], params=d["params"]))
    return out


def _orders_and_equity(tape: dict[str, pd.DataFrame], spec: StrategySpec
                       ) -> tuple[list[OrderRecord], pd.Series]:
    """The benchmark's own replay, keeping the raw order records."""
    captured: dict[str, Any] = {}
    real_run = SimRunner.run

    def keep(self: SimRunner, t: dict[str, pd.DataFrame]) -> Any:
        res = real_run(self, t)
        captured["orders"] = res.orders
        return res
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(SimRunner, "run", keep)
        equity, _trades, _n = replay(tape, spec, warmup=WARMUP, capital=CAPITAL,
                                     commission_bps=COMMISSION_BPS, slippage_bps=SLIPPAGE_BPS)
    return captured["orders"], equity


@pytest.fixture(scope="module")
def tape() -> dict[str, pd.DataFrame]:
    return _tape()


@pytest.fixture(scope="module", params=_specs(), ids=lambda s: s.id)
def baseline(request: pytest.FixtureRequest, tape: dict[str, pd.DataFrame]
             ) -> tuple[StrategySpec, list[OrderRecord], pd.Series]:
    spec = request.param
    orders, equity = _orders_and_equity(tape, spec)
    filled = [o for o in orders if o.status == "filled"]
    assert len(filled) >= 6, f"{spec.id}: too few fills ({len(filled)}) to test anything"
    return spec, orders, equity


def test_same_tape_twice_is_identical(baseline, tape) -> None:  # type: ignore[no-untyped-def]
    spec, orders, equity = baseline
    orders2, equity2 = _orders_and_equity(tape, spec)
    assert orders2 == orders
    pd.testing.assert_series_equal(equity2, equity)


def test_changing_the_future_does_not_change_the_past(baseline, tape) -> None:  # type: ignore[no-untyped-def]
    spec, orders, equity = baseline
    index = next(iter(tape.values())).index
    k = WARMUP + (len(index) - WARMUP) // 2
    cut = index[k]
    rng = np.random.default_rng(99)
    poisoned = {}
    for sym, df in tape.items():
        df = df.copy()
        after = df.index > cut
        # Wild, different prices from day k's close on (day k's open is kept:
        # orders decided on day k-1 fill there).
        shock = np.exp(np.cumsum(rng.normal(0.0, 0.08, after.sum())))
        base = float(df.loc[cut, "open"])
        for col in ("open", "high", "low", "close"):
            df.loc[after, col] = base * shock
        df.loc[after, "high"] = df.loc[after, "close"] * 1.05
        df.loc[after, "low"] = df.loc[after, "close"] * 0.95
        df.loc[cut, "close"] = base * 1.3
        df.loc[cut, "high"] = base * 1.35
        df.loc[cut, "low"] = base * 0.7
        poisoned[sym] = df
    orders2, equity2 = _orders_and_equity(poisoned, spec)

    before = [o for o in orders if o.time < cut]
    assert before, "pick k later: no orders before the cut"
    assert [o for o in orders2 if o.time < cut] == before, "future prices changed past orders"
    pd.testing.assert_series_equal(equity2[equity2.index < cut], equity[equity.index < cut])
    # And the poison did reach the replay (the test can see a difference at all).
    assert not equity2[equity2.index > cut].equals(equity[equity.index > cut])


def test_fills_are_the_next_open_or_the_stop_with_costs(baseline, tape) -> None:  # type: ignore[no-untyped-def]
    spec, orders, _equity = baseline
    slip = FixedSlippage(bps=SLIPPAGE_BPS).bps / 10_000
    for o in orders:
        if o.status != "filled":
            continue
        df = tape[o.symbol]
        nxt = df.index.searchsorted(o.time, side="right")
        assert nxt < len(df), f"{o}: filled after the last bar"
        assert df.index[nxt] > o.time
        side = 1 + slip if o.side == "buy" else 1 - slip
        expected = float(df["open"].iloc[nxt]) * side
        if o.price != pytest.approx(expected, rel=1e-9):
            # A stop hit during bar o.time, as the live loop would sell it: at
            # the level, or at the open when the price gapped past it.
            assert o.side == "sell" and o.notes.startswith("stop-loss"), (spec.id, o)
            bar, level = df.loc[o.time], float(o.notes.split()[1])
            assert float(bar["low"]) <= level + 1e-4, (spec.id, o)
            touched = min(level, float(bar["open"]))
            assert o.price == pytest.approx(touched * side, rel=1e-5), (spec.id, o)
        assert o.commission == pytest.approx(o.price * o.quantity * COMMISSION_BPS / 10_000,
                                             rel=1e-9, abs=1e-7), o


def test_final_equity_is_fills_minus_costs_plus_open_positions(baseline, tape) -> None:  # type: ignore[no-untyped-def]
    spec, orders, equity = baseline
    cash = CAPITAL
    qty: dict[str, float] = {}
    for o in orders:
        if o.status != "filled":
            continue
        signed = o.quantity if o.side == "buy" else -o.quantity
        cash -= signed * float(o.price or 0.0) + o.commission
        qty[o.symbol] = qty.get(o.symbol, 0.0) + signed
    last = equity.index[-1]
    value = sum(q * float(tape[s].loc[:last, "close"].iloc[-1]) for s, q in qty.items())
    assert cash + value == pytest.approx(float(equity.iloc[-1]), rel=1e-9, abs=0.01), spec.id
