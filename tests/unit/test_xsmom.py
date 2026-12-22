"""Cross-sectional momentum: ranking without look-ahead, holding rules, engine behaviour."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest

from trading_ai.brokers.paper import CommissionModel
from trading_ai.core.models import RiskParameters, SignalDirection, TimeFrame
from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig
from trading_ai.sim import FixedSlippage, SimRunner
from trading_ai.strategies import StrategyContext, StrategyMode, StrategyRouter, StrategySpec
from trading_ai.strategies.registry import default_registry
from trading_ai.strategies.xsmom import MomentumSelector, XSMOMParams, XSMOMStrategy

CFG = XSMOMParams(lookback=60, skip=5, top_n=2, keep_n=3, market_sma=0, stop_atr=4.0)
DAYS = pd.bdate_range("2020-01-01", periods=200, tz="UTC")
NAMES = list("ABCDEF")


def _closes(drifts: list[float] | None = None, seed: int = 1) -> pd.DataFrame:
    """A is the strongest, F the weakest."""
    drifts = drifts or [0.006, 0.004, 0.002, 0.0, -0.002, -0.004]
    noise = np.random.default_rng(seed).normal(0, 0.002, (len(DAYS), len(drifts)))
    return pd.DataFrame(100 * np.exp(np.cumsum(noise + drifts, axis=0)),
                        index=DAYS, columns=NAMES[:len(drifts)])


def _bars(close: pd.Series) -> pd.DataFrame:
    return pd.DataFrame({"open": close, "high": close * 1.005, "low": close * 0.995,
                         "close": close, "volume": 1e6})


def _selector(closes: pd.DataFrame, cfg: XSMOMParams = CFG, members=None, **kw) -> MomentumSelector:
    return MomentumSelector(cfg, closes, members or (lambda _day: NAMES), **kw)


def _ctx(closes: pd.DataFrame, sym: str, day: pd.Timestamp, held: bool = False) -> StrategyContext:
    return StrategyContext(symbol=sym, bars={TimeFrame.D1: _bars(closes[sym].loc[:day])},
                           primary=TimeFrame.D1, now=datetime.now(UTC),
                           positions={sym: object()} if held else {})  # type: ignore[dict-item]


# ── the ranking ──────────────────────────────────────────────

def test_picks_the_strongest_in_order():
    assert _selector(_closes()).targets(DAYS[-1]) == {"A": 0, "B": 1}


def test_nothing_before_a_full_history():
    assert _selector(_closes()).targets(DAYS[CFG.lookback - 1]) == {}


def test_future_prices_never_change_todays_list():
    closes = _closes()
    day = DAYS[130]
    changed = closes.copy()
    changed.loc[changed.index > day] = changed.loc[changed.index > day, NAMES[::-1]].to_numpy() * 9
    assert _selector(closes).targets(day) == _selector(changed).targets(day)


def test_skips_the_most_recent_bars():
    closes = _closes()
    sel = _selector(closes)
    last = DAYS[sel._rebalances[-1]]
    spiked = closes.copy()
    spiked.loc[last, "F"] *= 50          # today's jump is inside the skipped month
    assert _selector(spiked).targets(last) == sel.targets(last)


def test_only_index_members_that_day():
    cut = DAYS[120]
    sel = _selector(_closes(), members=lambda day: NAMES[1:] if day > cut else NAMES)
    assert "A" in sel.targets(DAYS[110])
    assert "A" not in sel.targets(DAYS[-1])


def test_a_stock_without_a_price_today_is_not_picked():
    closes = _closes()
    closes.loc[DAYS[100]:, "A"] = np.nan
    assert "A" not in _selector(closes).targets(DAYS[-1])


def test_buffer_keeps_a_holding_that_slips():
    closes = _closes([0.004, 0.003, 0.0, -0.001, -0.002, -0.004])
    # C overtakes B late on: B falls to rank 2, still inside keep_n=3.
    closes.loc[DAYS[120]:, "C"] *= np.exp(0.02 * np.arange(1, len(DAYS) - 119))
    assert set(_selector(closes).targets(DAYS[-1])) != set(
        _selector(closes, replace(CFG, keep_n=2)).targets(DAYS[-1]))


def test_calm_half_leaves_out_the_wild_ones():
    closes = _closes()
    wild = np.exp(np.random.default_rng(3).normal(0, 0.08, len(DAYS)))
    closes["A"] = closes["A"] * wild
    assert "A" not in _selector(closes, replace(CFG, calm_half=True)).targets(DAYS[-1])


def test_market_filter():
    up = pd.Series(np.linspace(100, 200, len(DAYS)), index=DAYS)
    cfg = replace(CFG, market_sma=50)
    assert _selector(_closes(), cfg, market=up).targets(DAYS[-1])
    assert _selector(_closes(), cfg, market=up[::-1].set_axis(DAYS)).targets(DAYS[-1]) == {}
    with pytest.raises(ValueError, match="market series"):
        _selector(_closes(), cfg)


def test_daily_filter_reacts_between_rankings():
    market = pd.Series(100.0 + np.arange(len(DAYS)), index=DAYS)
    sel_days = _selector(_closes())._rebalances
    crash = sel_days[-1] + 3
    market.iloc[crash:] = 50.0
    monthly = replace(CFG, market_sma=50)
    assert _selector(_closes(), monthly, market=market).targets(DAYS[crash])
    assert not _selector(_closes(), replace(monthly, daily_filter=True),
                         market=market).targets(DAYS[crash])


@pytest.mark.parametrize("bad", [{"skip": 60}, {"top_n": 0}, {"keep_n": 1}, {"stop_atr": 0}])
def test_bad_params(bad):
    with pytest.raises(ValueError):
        replace(CFG, **bad)


# ── one symbol's intents ─────────────────────────────────────

def test_entry_exit_and_no_buy_back_after_a_stop():
    closes = _closes()
    strat = XSMOMStrategy(_selector(closes))
    day = DAYS[strat.selector._rebalances[-1]]
    (buy,) = strat.on_bars(_ctx(closes, "A", day))
    assert buy.direction == SignalDirection.LONG
    assert buy.stop < closes["A"][day] < buy.target
    assert strat.on_bars(_ctx(closes, "A", day, held=True)) == []
    assert strat.on_bars(_ctx(closes, "A", day)) == []       # stopped out: wait for next month
    (sell,) = XSMOMStrategy(_selector(closes)).on_bars(_ctx(closes, "F", day, held=True))
    assert sell.direction == SignalDirection.SHORT


def test_not_available_to_the_live_config():
    """Research only until it passes the promotion gates."""
    assert "xsmom" not in default_registry().kinds


# ── through the engine ───────────────────────────────────────

@pytest.mark.parametrize("allow_short", [False, True])
def test_engine_holds_within_limits_and_never_goes_short(allow_short):
    closes = _closes()
    # The leader collapses, so it must be sold (by its stop or the next ranking).
    closes.loc[DAYS[140]:, "A"] *= np.exp(-0.03 * np.arange(1, len(DAYS) - 139))
    sel = _selector(closes)
    exposure: list[float] = []

    def factory(broker, clock):
        gens = {s: StrategyRouter(s, [(StrategySpec("xsmom", "xsmom", mode=StrategyMode.PAPER),
                                       XSMOMStrategy(sel))],
                                  positions=lambda: {p.symbol: p for p in broker.get_positions()})
                for s in NAMES}
        engine = DecisionEngine(broker, gens, risk_params=RiskParameters(), clock=clock,
                                config=EngineConfig(primary_timeframe=TimeFrame.D1,
                                                    allow_short=allow_short))
        submit = broker.submit_order

        def watched(order):
            out = submit(order)
            for p in broker.get_positions():
                assert p.side.value == "buy"
                exposure.append(p.quantity * p.avg_entry_price / 100_000)
            return out

        broker.submit_order = watched
        return engine

    res = SimRunner(factory, commission=CommissionModel(pct_fee=0.0005),
                    slippage=FixedSlippage(bps=2.0), fill_timing="next_open", warmup_bars=30,
                    max_history=60).run({s: _bars(closes[s]) for s in NAMES})
    assert not res.errors
    sides = [(o.symbol, o.side) for o in res.orders]
    assert ("A", "buy") in sides and ("A", "sell") in sides
    assert max(exposure) < RiskParameters().max_position_size_pct * 1.1   # cap + price drift
