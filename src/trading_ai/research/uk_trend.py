"""
The slow trend rule on UK-listed funds, in pounds (research only, places no orders).

Hold a fund's share of the money only while its latest month-end close is above
the average of its last ten month-end closes (Faber, 2007); keep the rest in
cash. The same functions give the monthly signal and the backtest, so what is
signalled is what was tested.

``target_weights`` is meant for live use on current prices. ``backtest`` never
looks past 2022: 2023 onwards is the project's reserved final test.
"""

from __future__ import annotations

from collections.abc import Mapping

import numpy as np
import pandas as pd

#: Yahoo symbols, fixed before any result was seen.
FUNDS: dict[str, str] = {
    "IGUS.L": "US shares, hedged to pounds",
    "IGWD.L": "world shares, hedged to pounds",
    "IGLT.L": "UK government bonds (gilts)",
    "GBSP.L": "gold, hedged to pounds",
    "IUKP.L": "UK property",
}
MONTHS = 10
WEIGHT = 0.10          # per fund: today's ceiling for a fund outside risk.policy.BROAD_ETFS
COST = 0.0010          # spread and slippage on every pound traded
STALE = pd.Timedelta(days=4)     # a month end after a long weekend
BAD_PRINT = 0.12                 # a one-day move too large to act on unchecked
BACKTEST_END = pd.Timestamp("2022-12-31")

# Bank of England Bank Rate changes, per cent (bankofengland.co.uk/boeapps/database/Bank-Rate.asp).
_BANK_RATE = (
    ("2008-12-04", 2.0), ("2009-01-08", 1.5), ("2009-02-05", 1.0), ("2009-03-05", 0.5),
    ("2016-08-04", 0.25), ("2017-11-02", 0.5), ("2018-08-02", 0.75), ("2020-03-11", 0.25),
    ("2020-03-19", 0.10), ("2021-12-16", 0.25), ("2022-02-03", 0.5), ("2022-03-17", 0.75),
    ("2022-05-05", 1.0), ("2022-06-16", 1.25), ("2022-08-04", 1.75), ("2022-09-22", 2.25),
    ("2022-11-03", 3.0), ("2022-12-15", 3.5),
)


def clean(close: pd.Series) -> pd.Series:
    """
    Daily closes with plain dates and Yahoo's one-day unit glitches removed.

    A move of more than 12% that is undone the next day is a bad print. One that
    stays is either a pence/pounds switch or a real event, and is refused so a
    person looks at it.
    """
    s = close.copy()
    s.index = pd.DatetimeIndex(s.index).tz_localize(None).normalize()
    s = s[~s.index.duplicated(keep="last")].sort_index()
    s = s[s > 0].dropna()
    move = s.pct_change()
    back = s.shift(-1) / s - 1
    s = s[~((move.abs() > BAD_PRINT) & (back.abs() > BAD_PRINT) & (move * back < 0))]
    jumps = s.pct_change().abs()
    if (jumps > 0.5).any():
        raise ValueError(f"price jumps over 50% on {jumps.idxmax():%Y-%m-%d}: check the units")
    return s


def month_end_closes(close: pd.Series, asof: pd.Timestamp) -> pd.Series:
    """The last close of every month that had finished by ``asof``."""
    done = close[close.index < asof.normalize().replace(day=1)]
    return done.groupby(done.index.to_period("M")).last()


def holding(monthly: pd.Series) -> pd.Series:
    """True for each month end at which the rule says hold (False until ten months exist)."""
    return monthly > monthly.rolling(MONTHS).mean()


def target_weights(closes: Mapping[str, pd.Series], asof: pd.Timestamp,
                   weight: float = WEIGHT) -> dict[str, float]:
    """
    The share of the account each fund should have during ``asof``'s month.

    Raises ``ValueError`` if a fund's prices are missing or stop more than a
    few days before the month end, or if the latest one jumped by more than
    12% (nothing after it can yet show whether it is a bad print): no signal is
    better than a wrong one.
    """
    asof = pd.Timestamp(asof)
    month_start = asof.normalize().replace(day=1)
    out: dict[str, float] = {}
    for fund in FUNDS:
        if fund not in closes:
            raise ValueError(f"no prices for {fund}")
        s = clean(closes[fund])
        s = s[s.index < month_start]
        if s.empty or month_start - s.index[-1] > STALE:
            raise ValueError(f"prices for {fund} stop before the last month end")
        if len(s) > 1 and abs(s.iloc[-1] / s.iloc[-2] - 1) > BAD_PRINT:
            raise ValueError(f"the last price for {fund} moved over {BAD_PRINT:.0%}: check it")
        monthly = month_end_closes(s, asof).tail(MONTHS)
        if len(monthly) < MONTHS:
            raise ValueError(f"{fund} has under {MONTHS} months of prices")
        out[fund] = weight if monthly.iloc[-1] > monthly.mean() else 0.0
    return out


def bank_rate(days: pd.DatetimeIndex) -> pd.Series:
    """Bank Rate in force on each day, as a fraction per year."""
    table = pd.Series({pd.Timestamp(d): r / 100 for d, r in _BANK_RATE})
    if len(days) and days[0] < table.index[0]:
        raise ValueError(f"no Bank Rate before {table.index[0]:%Y-%m-%d}")
    return table.reindex(days, method="ffill")


def signal_months(closes: pd.DataFrame) -> pd.DataFrame:
    """Per month (rows) and fund (columns): 1 where the rule holds it the month after."""
    monthly = closes.groupby(closes.index.to_period("M")).last()
    return pd.DataFrame({f: holding(monthly[f]) for f in closes}).astype(float)


def backtest(closes: pd.DataFrame, held: pd.DataFrame, start: str, end: str,
             weight: float = WEIGHT, cost: float = COST) -> pd.DataFrame:
    """
    Daily returns of holding ``weight`` of each fund wherever ``held`` said so at
    the previous month end, with the rest at Bank Rate. Trades happen at the
    close of the first day after the month end.

    Returns columns ``ret``, ``cash`` and ``invested``.
    """
    closes = closes.loc[:BACKTEST_END]
    days = closes.index
    month = days.to_period("M")
    wanted = held.shift(1).reindex(month).fillna(0.0).to_numpy() * weight
    # The new month's weights start earning after its first day's close.
    w = np.vstack([wanted[:1], wanted[:-1]])
    funds = closes.pct_change(fill_method=None).fillna(0.0).to_numpy()
    gap = pd.Series(days, index=days).diff().dt.days.fillna(0).to_numpy()
    cash = bank_rate(days).to_numpy() * gap / 365
    turnover = np.abs(np.diff(wanted, axis=0, prepend=wanted[:1])).sum(axis=1)
    ret = (w * funds).sum(axis=1) + (1 - w.sum(axis=1)) * cash - turnover * cost
    out = pd.DataFrame({"ret": ret, "cash": cash, "invested": w.sum(axis=1)}, index=days)
    return out.loc[start:end]


def summary(run: pd.DataFrame) -> dict[str, float]:
    """Yearly return, the same for cash, worst fall, Sharpe over cash, share invested."""
    years = (run.index[-1] - run.index[0]).days / 365.25
    equity = (1 + run["ret"]).cumprod()
    excess = run["ret"] - run["cash"]
    spread = float(excess.std())
    return {
        "cagr": float(equity.iloc[-1] ** (1 / years) - 1),
        "cash": float((1 + run["cash"]).prod() ** (1 / years) - 1),
        "worst": float((equity / equity.cummax().clip(lower=1.0) - 1).min()),
        "sharpe": float(excess.mean() / spread * np.sqrt(252)) if spread > 1e-9 else 0.0,
        "invested": float(run["invested"].mean()),
    }


def random_timing(closes: pd.DataFrame, held: pd.DataFrame, start: str, end: str,
                  draws: int = 2000, seed: int = 0) -> np.ndarray:
    """
    Sharpe over cash of the rule with its timing destroyed: each fund's own in/out
    history is slid to a random month (wrapping round), which keeps how long it
    is held and how often it switches.
    """
    rng = np.random.default_rng(seed)
    months = pd.period_range(start, end, freq="M")
    window = held.reindex(months.union([months[0] - 1])).fillna(0.0).to_numpy()
    index = months.union([months[0] - 1])
    out = np.empty(draws)
    for i in range(draws):
        shifted = np.column_stack([np.roll(window[:, j], rng.integers(len(window)))
                                   for j in range(window.shape[1])])
        fake = pd.DataFrame(shifted, index=index, columns=held.columns)
        out[i] = summary(backtest(closes, fake, start, end))["sharpe"]
    return out
