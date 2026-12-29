"""The shared signal scorer: finds planted effects, ignores chance, and never peeks."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from trading_ai.research.data.loader import Universe
from trading_ai.research.signals import (
    TUNING,
    future_leaks,
    hold_after,
    members_panel,
    score_held,
    score_signals,
    self_check,
)
from trading_ai.research.signals import panel as panel_module
from trading_ai.research.signals.scoring import _p

HALVES = (("2006-01-02", "2006-12-29"), ("2021-01-04", "2021-12-31"))
DAYS = pd.DatetimeIndex([d for a, b in HALVES for d in pd.bdate_range(a, b, tz="UTC")])


def opens_from(moves: np.ndarray) -> pd.DataFrame:
    """Opening prices whose move from open t to open t+1 is moves[t]."""
    steps = np.vstack([np.zeros((1, moves.shape[1])), np.log1p(moves[:-1])])
    return pd.DataFrame(100 * np.exp(steps.cumsum(axis=0)), index=DAYS,
                        columns=[f"S{i}" for i in range(moves.shape[1])])


def noise(names: int, seed: int = 0) -> np.ndarray:
    return np.random.default_rng(seed).normal(0, 0.01, (len(DAYS), names))


def signals(names: int, share: float = 0.03, seed: int = 1) -> pd.DataFrame:
    on = np.random.default_rng(seed).random((len(DAYS), names)) < share
    return pd.DataFrame(on, index=DAYS, columns=[f"S{i}" for i in range(names)])


def test_a_signal_is_held_from_the_next_open():
    s = signals(1, 0)
    s.iloc[10, 0] = True
    assert np.flatnonzero(hold_after(s, 3)["S0"]).tolist() == [11, 12, 13]
    assert np.flatnonzero(hold_after(s, 3, lag=2)["S0"]).tolist() == [12, 13, 14]
    with pytest.raises(ValueError, match="lag must be at least 1"):
        hold_after(s, 3, lag=0)


def test_the_move_of_the_signal_day_itself_earns_nothing():
    s = signals(20)
    moves = noise(20)
    moves[s.to_numpy()] += 0.05      # open t to open t+1: over before it can be bought
    out = score_signals(s, opens_from(moves), "plus", hold=1, halves=HALVES)
    assert abs(out.by_day.effect) < 50 and out.by_day.p > 0.01


@pytest.mark.parametrize("direction,size", [("plus", 0.004), ("minus", -0.004)])
def test_a_planted_effect_is_found_in_the_expected_direction_only(direction, size):
    s = signals(20)
    moves = noise(20) + size * hold_after(s, 5).to_numpy()
    out = score_signals(s, opens_from(moves), direction, hold=5, halves=HALVES)
    for w in (out.by_day, out.by_holding):
        assert w.p < 0.001
        assert abs(w.effect) > 20
    assert out.right_sign and out.survives_lag
    assert out.pays_costs is (True if direction == "plus" else None)
    other = score_signals(s, opens_from(moves), "minus" if direction == "plus" else "plus",
                          hold=5, halves=HALVES)
    assert other.by_day.p > 0.99 and not other.right_sign and not other.survives_lag


def test_random_signals_pass_the_five_percent_line_about_five_percent_of_the_time():
    opens = opens_from(noise(10, seed=5))
    ps = [score_signals(signals(10, seed=100 + i), opens, "plus", hold=3, halves=HALVES,
                        shuffles=2000).by_day.p for i in range(200)]
    assert 0.01 <= np.mean(np.array(ps) < 0.05) <= 0.10
    assert 0.4 < np.mean(ps) < 0.6


def test_the_figures_match_a_sum_done_by_hand():
    moves = np.zeros((len(DAYS), 3))
    held = pd.DataFrame(False, index=DAYS, columns=["S0", "S1", "S2"])
    for start in (0, 261):           # first day of each half's prices, then 40 days in
        d = start + 40
        held.iloc[d, 0] = True                       # one name: beats the average by 2%
        moves[d] = [0.03, 0.0, 0.0]
        held.iloc[d + 1, :2] = True                  # two names: 1% and 0% above
        moves[d + 1] = [0.01, 0.0, -0.01]
    out = score_held(held, opens_from(moves), "plus", halves=HALVES, cost_bps=10)
    assert out.by_day.effect == pytest.approx((200 + 50) / 2, abs=1e-6)
    assert out.by_holding.effect == pytest.approx((200 + 100 + 0) / 3, abs=1e-6)
    # S0 pays once on day one, S1 once on day two, each a whole round trip
    assert out.by_day.net == pytest.approx((190 + 45) / 2, abs=1e-6)
    assert out.by_holding.net == pytest.approx((190 + 100 - 10) / 3, abs=1e-6)
    assert out.entries == (2, 2) and out.days_held == (2, 2)


def test_quiet_days_can_make_the_two_averages_disagree():
    moves = np.zeros((len(DAYS), 20))
    held = pd.DataFrame(False, index=DAYS, columns=[f"S{i}" for i in range(20)])
    for start in (0, 261):
        for d in range(start + 30, start + 200, 10):
            held.iloc[d, 0], moves[d, 0] = True, 0.02                  # one name, good day
            held.iloc[d + 1, :10], moves[d + 1, :10] = True, -0.01     # ten names, bad day
    out = score_held(held, opens_from(moves), "plus", halves=HALVES)
    assert out.by_day.effect > 0 > out.by_holding.effect
    assert not out.right_sign


def test_one_symbol_is_compared_with_its_other_days():
    held = pd.DataFrame(False, index=DAYS, columns=["S0"])
    held.iloc[5::10] = True
    moves = np.where(held.to_numpy(), 0.004, 0.001)
    out = score_held(held, opens_from(moves), "plus", halves=HALVES, cost_bps=10)
    assert out.by_day.effect == pytest.approx(30, abs=1e-6) == out.by_holding.effect
    assert out.by_day.net == pytest.approx(20, abs=1e-6)


def test_names_outside_the_index_do_not_count():
    s = signals(6, 0.05)
    moves = noise(6)
    moves[:, 5] += 0.05                                  # a big winner that was not a member
    members = pd.DataFrame(True, index=DAYS, columns=s.columns)
    members["S5"] = False
    with_it = score_signals(s, opens_from(moves), "plus", hold=3, halves=HALVES, members=members)
    five = [c for c in s if c != "S5"]
    without = score_signals(s[five], opens_from(moves)[five], "plus", hold=3, halves=HALVES)
    assert with_it.by_day == without.by_day and with_it.by_holding == without.by_holding


def test_nothing_after_a_half_ends_is_used():
    s = signals(8)
    moves = noise(8)
    before = score_signals(s, opens_from(moves), "plus", hold=5, halves=HALVES)
    last_of_first_half = DAYS.get_indexer([pd.Timestamp("2006-12-29", tz="UTC")])[0]
    moves[last_of_first_half] += np.linspace(-0.3, 0.3, 8)     # jump into the gap between halves
    after = score_signals(s, opens_from(moves), "plus", hold=5, halves=HALVES)
    assert after.by_day.effect == pytest.approx(before.by_day.effect, abs=1e-6)


def test_missing_prices_are_left_out():
    opens = opens_from(noise(5))
    opens.iloc[100:120, 2] = np.nan
    out = score_signals(signals(5, 0.1), opens, "plus", hold=3, halves=HALVES)
    assert np.isfinite([out.by_day.effect, out.by_day.p, out.by_holding.effect]).all()


def flat_holding(gap: slice) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """One five-day holding in each half, flat prices, S0 not a member during ``gap``."""
    held = pd.DataFrame(False, index=DAYS, columns=["S0", "S1"])
    members = pd.DataFrame(True, index=DAYS, columns=held.columns)
    for start in (40, 301):
        held.iloc[start:start + 5, 0] = True
        members.iloc[start + gap.start:start + gap.stop, 0] = False
    return held, opens_from(np.zeros((len(DAYS), 2))), members


@pytest.mark.parametrize("gap,days", [
    (slice(0, 0), 5),    # no gap
    (slice(0, 1), 4),    # joins on the second day: still pays
    (slice(2, 3), 4),    # a gap part way through: pays once, not twice
])
def test_each_holding_pays_its_costs_exactly_once(gap, days):
    held, opens, members = flat_holding(gap)
    out = score_held(held, opens, "plus", halves=HALVES, members=members, cost_bps=14)
    assert out.entries == (1, 1) and out.days_held == (days, days)
    assert out.by_day.net == pytest.approx(-14 / days, abs=1e-6)
    assert out.by_holding.net == pytest.approx(-14 / days, abs=1e-6)


def test_buying_again_after_selling_pays_again():
    held, opens, members = flat_holding(slice(0, 0))
    held.iloc[42, 0] = held.iloc[303, 0] = False
    out = score_held(held, opens, "plus", halves=HALVES, members=members)
    assert out.entries == (2, 2)


def test_held_on_every_scored_day_is_refused():
    opens = opens_from(noise(1))
    opens.iloc[100:110] = np.nan
    held = opens.notna() & opens.shift(-1).notna()
    with pytest.raises(ValueError, match="nothing to compare"):
        score_held(held, opens, "plus", halves=HALVES)


def test_a_missing_effect_has_no_p_and_missing_shifts_count_against():
    with pytest.raises(ValueError, match="no p"):
        _p(float("nan"), np.zeros(9), 1.0, 1000)
    assert _p(1.0, np.array([0.0] * 5 + [np.nan] * 4), 1.0, 1000) == pytest.approx(0.5)


def test_the_same_seed_gives_the_same_answer():
    s, opens = signals(8), opens_from(noise(8))
    assert score_signals(s, opens, "plus", hold=5, halves=HALVES) == score_signals(
        s, opens, "plus", hold=5, halves=HALVES)


def test_self_check_passes_on_sound_data():
    s = hold_after(signals(20), 5)
    checks = self_check(s, opens_from(noise(20)), halves=HALVES, trials=200)
    assert checks.ok, checks


def test_self_check_ignores_the_moves_that_made_the_signal():
    """A basket picked by its last 20 days' return has unusual returns just before its dates."""
    moves = noise(20, seed=3)
    past = pd.DataFrame(moves, index=DAYS).rolling(20).sum()
    picks = past.rank(axis=1, pct=True).to_numpy() > 0.8
    held = hold_after(pd.DataFrame(picks, index=DAYS, columns=signals(20).columns), 5)
    false = [self_check(held, opens_from(moves), halves=HALVES, seed=i).false_alarms
             for i in range(3)]
    assert max(false) <= 0.08, false


def slow_basket(turnover: int, seed: int) -> pd.DataFrame:
    """Four of 20 names, all picked again every ``turnover`` days."""
    rng = np.random.default_rng(seed)
    held = np.zeros((len(DAYS), 20), dtype=bool)
    for start in range(0, len(DAYS), turnover):
        held[start:start + turnover, rng.choice(20, 4, replace=False)] = True
    return pd.DataFrame(held, index=DAYS, columns=signals(20).columns)


@pytest.mark.parametrize("turnover", [5, 130])
def test_an_effect_of_the_detectable_size_is_found_about_four_times_in_five(turnover):
    """Planted by hand in fresh prices, so this does not lean on how the figure is worked out."""
    said, found = [], []
    for i in range(60):
        held = slow_basket(turnover, i)
        quiet = noise(20, seed=500 + i)
        size = score_held(held, opens_from(quiet), "plus", halves=HALVES, shuffles=2000,
                          seed=i).by_day.detectable
        # Four of 20 names carry it, so 0.8 of what is planted shows against the average.
        fresh = noise(20, seed=900 + i) + size / 1e4 / 0.8 * held.to_numpy()
        found.append(score_held(held, opens_from(fresh), "plus", halves=HALVES,
                                shuffles=2000, seed=i).by_day.p < 0.05)
        said.append(size)
    assert np.isfinite(said).all()
    assert 0.6 <= np.mean(found) <= 0.95, np.mean(found)


def test_holding_every_member_has_no_detectable_size():
    held = pd.DataFrame(True, index=DAYS, columns=signals(5).columns)
    out = score_held(held, opens_from(noise(5)), "plus", halves=HALVES)
    assert out.by_day.detectable == float("inf")


def test_a_period_too_short_to_try_other_dates_says_so():
    short = (("2006-01-02", "2006-06-30"),)
    held, opens = hold_after(signals(8), 5), opens_from(noise(8))
    assert np.isnan(score_held(held, opens, "plus", halves=short).by_day.detectable)
    with pytest.raises(ValueError, match="at least 150 days"):
        self_check(held, opens, halves=short)


def test_register_cells_fit_the_register_and_can_be_read_back(tmp_path):
    from trading_ai.research.signals import read_register

    out = score_signals(signals(20), opens_from(noise(20)), "plus", hold=5, halves=HALVES)
    (tmp_path / "lane.md").write_text(
        "| # | Idea | Variants run | p (random dates) | Result |\n|---|---|---|---|---|\n"
        f"| A1 | x | 1 | {out.register_cells()}\n", encoding="utf-8")
    assert read_register(tmp_path)[0].p == pytest.approx(out.by_day.p, abs=1e-4)


@pytest.mark.parametrize("halves", [
    (("2006-01-02", "2009-01-02"),), (("2017-12-01", "2019-02-01"),), (("2022-06-01", "2023-01-01"),),
])
def test_reserved_years_are_refused(halves):
    with pytest.raises(ValueError, match="reserved years"):
        score_signals(signals(3), opens_from(noise(3)), "plus", hold=5, halves=halves)


def test_the_default_periods_are_not_reserved():
    index = pd.bdate_range("2006-01-02", "2022-12-30", tz="UTC")
    held = pd.DataFrame(False, index=index, columns=["SPY"])
    held.iloc[::7] = True
    prices = pd.DataFrame(100.0, index=index, columns=["SPY"]) + np.arange(len(index))[:, None]
    assert len(score_held(held, prices, "plus").by_day.halves) == len(TUNING)


def test_bad_input_is_refused():
    s, opens = signals(3), opens_from(noise(3))
    with pytest.raises(ValueError, match="same days and symbols"):
        score_signals(s.iloc[1:], opens, "plus", hold=5, halves=HALVES)
    with pytest.raises(ValueError, match="True or False"):
        score_signals(s.astype(float), opens, "plus", hold=5, halves=HALVES)
    with pytest.raises(ValueError, match="direction"):
        score_signals(s, opens, "up", hold=5, halves=HALVES)
    with pytest.raises(ValueError, match="2,000"):
        score_signals(s, opens, "plus", hold=5, halves=HALVES, shuffles=100)
    with pytest.raises(ValueError, match="nothing is held"):
        score_signals(s & False, opens, "plus", hold=5, halves=HALVES)
    with pytest.raises(ValueError, match="above zero"):
        score_signals(s, opens * 0, "plus", hold=5, halves=HALVES)


def test_future_leaks_counts_signals_that_change():
    prices = {"close": opens_from(noise(4))}
    assert future_leaks(lambda p: p["close"] > p["close"].shift(1), prices) == 0
    assert future_leaks(lambda p: p["close"] > p["close"].mean(), prices) > 0


def test_members_panel_repicks_each_quarter_without_hindsight(monkeypatch):
    index = pd.bdate_range("2005-01-03", "2006-12-29", tz="UTC")
    bars = pd.DataFrame({f: 1.0 for f in panel_module.FIELDS}, index=index)
    asked = []

    def pick(group, day):
        asked.append(day)
        return Universe(day, 2, ("A", "B") if day < "2006-07-01" else ("A", "C"), 2, ())

    monkeypatch.setattr(panel_module, "universe", pick)
    monkeypatch.setattr(panel_module, "load", lambda group, symbols: {s: bars for s in symbols})
    out = members_panel("stocks_2005", "2006-03-01", "2006-09-29")
    assert asked == ["2006-03-01", "2006-04-01", "2006-07-01"]
    m = out.members
    assert m.index[0] == index[0] and m.index[-1] == pd.Timestamp("2006-09-29", tz="UTC")
    assert not m.loc[:"2006-02-28"].to_numpy().any()
    assert m.loc["2006-06-30"].tolist() == [True, True, False]
    assert m.loc["2006-07-03"].tolist() == [True, False, True]
    assert m.loc["2006-09-29"].any()
