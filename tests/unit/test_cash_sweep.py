"""Paper T-bill sweep."""

import pandas as pd
import pytest

from trading_ai.brokers.paper import PaperBroker
from trading_ai.portfolio.cash_sweep import CashSweep, SweepConfig, from_env

IDX = pd.date_range("2025-01-06", periods=6, freq="B", tz="UTC")
FUND = pd.Series([100 * 1.0002 ** i for i in range(6)], index=IDX)


def _sweep(prices: pd.Series = FUND, **kw):
    broker = PaperBroker(initial_capital=100_000)
    day = [0]
    sweep = CashSweep(broker, lambda: prices.iloc[: day[0] + 1],
                      SweepConfig(**{"cost_bps": 0.0, **kw}))
    return broker, day, sweep


def test_idle_cash_earns_the_fund_return_and_keeps_the_reserve():
    broker, day, sweep = _sweep()
    assert sweep.accrue() == 0.0                       # first sight: nothing earned yet
    assert sweep.swept == pytest.approx(95_000)
    day[0] = 1
    assert sweep.accrue() == pytest.approx(95_000 * 0.0002)
    assert sweep.accrue() == 0.0                       # same close twice pays once
    assert broker.get_account().cash == pytest.approx(100_019)


def test_spent_cash_earns_nothing_and_spread_is_charged():
    broker, day, sweep = _sweep(cost_bps=2.0)
    sweep.accrue()
    assert broker.get_account().cash == pytest.approx(100_000 - 95_000 * 0.0002)
    broker.adjust_cash(-90_000)                        # bought stock or withdrew
    left = broker.get_account().cash
    day[0] = 1
    assert sweep.accrue() < left * 0.0002              # earns on what is left, pays to sell
    assert sweep.swept <= broker.get_account().cash


def test_bad_or_missing_prices_credit_nothing():
    spike = FUND.copy()
    spike.iloc[1] = 130.0
    broker, day, sweep = _sweep(spike)
    sweep.accrue()
    day[0] = 1
    assert sweep.accrue() == 0.0

    def offline() -> pd.Series:
        raise ConnectionError("no data")

    assert CashSweep(broker, offline).accrue() == 0.0


def test_state_survives_a_restart(tmp_path):
    broker = PaperBroker(initial_capital=100_000)
    path = tmp_path / "sweep.json"
    CashSweep(broker, lambda: FUND.iloc[:1], SweepConfig(cost_bps=0), path).accrue()
    again = CashSweep(broker, lambda: FUND.iloc[:2], SweepConfig(cost_bps=0), path)
    assert again.accrue() == pytest.approx(95_000 * 0.0002)


def test_real_brokers_are_refused():
    with pytest.raises(TypeError):
        CashSweep(object(), lambda: FUND)  # type: ignore[arg-type]


def test_on_unless_turned_off_and_skips_todays_unfinished_bar():
    broker = PaperBroker(initial_capital=100_000)
    today = pd.Timestamp.now(tz="UTC").normalize()
    asked = []

    class Provider:
        def get_bars(self, symbol, timeframe, start, end):
            asked.append(symbol)
            return pd.DataFrame({"close": [100.0, 100.01, 130.0]},
                                index=[today - pd.Timedelta(days=d) for d in (2, 1, 0)])

    assert from_env(broker, Provider(), {"TRADING_SWEEP_ENABLED": "false"}) is None
    sweep = from_env(broker, Provider(), {}, state_path=None)
    assert sweep is not None
    assert list(sweep.closes()) == [100.0, 100.01]
    assert list(sweep.closes()) == [100.0, 100.01]
    assert asked == ["SGOV"]          # daily data: fetched once an hour at most


def test_a_small_account_sweeps_its_sale_proceeds_again():
    broker = PaperBroker(initial_capital=1_000)
    day = [0]
    sweep = CashSweep(broker, lambda: FUND.iloc[: day[0] + 1], SweepConfig(cost_bps=0.0))
    sweep.accrue()
    broker.adjust_cash(-75)          # buy one position
    day[0] = 1
    sweep.accrue()
    broker.adjust_cash(75)           # sell it again
    day[0] = 2
    sweep.accrue()
    assert sweep.swept == pytest.approx(0.95 * broker.get_account().equity, abs=1)
