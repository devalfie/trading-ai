"""The UK trend rule: what it signals and what the backtest may look at."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from trading_ai.research import uk_trend as uk

DAYS = pd.bdate_range("2019-01-01", "2023-03-31")


def rising() -> pd.Series:
    return pd.Series(np.linspace(100, 200, len(DAYS)), index=DAYS)


def test_signal_holds_rising_funds_and_drops_falling_ones():
    closes = {f: rising() for f in uk.FUNDS}
    closes["IGLT.L"] = rising()[::-1].set_axis(DAYS)
    weights = uk.target_weights(closes, pd.Timestamp("2022-06-15"))
    assert weights["IGUS.L"] == uk.WEIGHT and weights["IGLT.L"] == 0.0


def test_signal_ignores_the_unfinished_month():
    closes = {f: rising() for f in uk.FUNDS}
    crash = rising()
    crash.loc["2022-06-01":] *= 0.6
    closes["IGUS.L"] = crash.loc[:"2022-06-14"]
    assert uk.target_weights(closes, pd.Timestamp("2022-06-15"))["IGUS.L"] == uk.WEIGHT


def test_signal_refuses_stale_or_missing_prices():
    closes = {f: rising() for f in uk.FUNDS}
    closes["IGUS.L"] = rising().loc[:"2022-04-30"]
    with pytest.raises(ValueError, match="stop before"):
        uk.target_weights(closes, pd.Timestamp("2022-06-15"))
    del closes["IGUS.L"]
    with pytest.raises(ValueError, match="no prices"):
        uk.target_weights(closes, pd.Timestamp("2022-06-15"))


def test_signal_refuses_a_jump_in_the_last_price():
    closes = {f: rising().loc[:"2022-05-31"] for f in uk.FUNDS}
    closes["IGUS.L"].iloc[-1] *= 1.3
    with pytest.raises(ValueError, match="moved over"):
        uk.target_weights(closes, pd.Timestamp("2022-06-15"))


def test_signal_accepts_a_long_weekend_but_not_a_mid_month_close():
    closes = {f: rising().loc[:"2022-05-27"] for f in uk.FUNDS}
    assert uk.target_weights(closes, pd.Timestamp("2022-06-15"))["IGUS.L"] == uk.WEIGHT
    closes = {f: rising().loc[:"2022-05-26"] for f in uk.FUNDS}
    with pytest.raises(ValueError, match="stop before"):
        uk.target_weights(closes, pd.Timestamp("2022-06-15"))


def test_clean_drops_a_one_day_glitch_and_refuses_a_unit_switch():
    s = rising()
    s.iloc[50] *= 0.85
    assert DAYS[50] not in uk.clean(s).index
    s = rising()
    s.iloc[50:] /= 100
    with pytest.raises(ValueError, match="units"):
        uk.clean(s)


def test_backtest_trades_after_the_month_end_and_never_reads_past_2022():
    closes = pd.DataFrame({f: rising() for f in uk.FUNDS})
    held = uk.signal_months(closes)
    run = uk.backtest(closes, held, "2019-01-01", "2023-03-31")
    assert run.index[-1] <= uk.BACKTEST_END
    # Ten month ends exist at the end of October 2019; money moves in November.
    assert run.loc["2019-11-01", "invested"] == 0.0
    assert run.loc["2019-11-04", "invested"] == pytest.approx(5 * uk.WEIGHT)


def test_random_timing_is_repeatable():
    closes = pd.DataFrame({f: rising() for f in uk.FUNDS})
    held = uk.signal_months(closes)
    a = uk.random_timing(closes, held, "2020-01-01", "2021-12-31", draws=5)
    assert np.array_equal(a, uk.random_timing(closes, held, "2020-01-01", "2021-12-31", draws=5))
