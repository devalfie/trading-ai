"""Which stocks to hold: monthly rotation rules against buying SPY and holding.

Members of the S&P 500 on each decision day are ranked on data up to that
month-end close, the picks are bought in equal weight at the next open, and 7 bps
is charged on every dollar traded. Cash earns nothing. A stock that stops
trading is carried at its last price.

The grid and the rule that picks the one candidate are fixed here, before any
run: among variants whose Sharpe beats both SPY and the equal-weight pool in
both tuning windows, take the highest of the lower window Sharpe.

    python research/experiments/selection/study.py tune
    python research/experiments/selection/study.py holdout NAME   # log it first
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from itertools import product

import numpy as np
import pandas as pd

from trading_ai.research.data import load, universe

COST = 0.0007
TUNE = {
    "2006-08": ("stocks_2005", "etf_2005", "2006-02-01", "2008-12-31"),
    "2020-22": ("stocks_2019", "etf_2019", "2020-02-01", "2022-12-30"),
}
HOLDOUT = {
    "2009-12": ("stocks_2005", "etf_2005", "2009-02-01", "2012-09-12"),
    "2013-17": ("stocks_2012", "etf_2005", "2013-02-01", "2017-11-10"),
}
SIGNALS = ("mom12_1", "mom6_1", "high52", "trend", "lowvol", "momvol", "reversal")


@dataclass(frozen=True)
class Variant:
    signal: str          # a name in SIGNALS, or "pool" for every member
    count: int = 0       # names held; 0 holds all of them
    liquid: int = 0      # rank only within this many most traded; 0 means no filter
    filtered: bool = False  # sit in cash while SPY is under its 200-day average

    @property
    def name(self) -> str:
        parts = [self.signal]
        if self.count:
            parts.append(f"n{self.count}")
        if self.liquid:
            parts.append(f"liq{self.liquid}")
        if self.filtered:
            parts.append("spy200")
        return "-".join(parts)


GRID = [Variant(s, n, q, f) for s, n, q, f in
        product(SIGNALS, (10, 30), (0, 100), (False, True))]
POOLS = [Variant("pool", 0, q, f) for q, f in product((0, 100), (False, True))]


class Window:
    """Prices for one window as date x symbol tables, plus each month's picks."""

    def __init__(self, stocks: str, etfs: str, start: str, end: str) -> None:
        frames = load(stocks)
        spy = load(etfs, ["SPY"])["SPY"]
        days = spy.loc[:end].index
        close = pd.DataFrame({s: f["close"] for s, f in frames.items()}).reindex(days)
        opens = pd.DataFrame({s: f["open"] for s, f in frames.items()}).reindex(days)
        dollars = pd.DataFrame(
            {s: f["close"] * f["volume"] for s, f in frames.items()}).reindex(days)
        self.close = close.ffill()
        self.open = opens.fillna(self.close)
        self.spy = spy.loc[:end]
        self.days = days[days >= pd.Timestamp(start, tz="UTC")]
        returns = close.pct_change(fill_method=None)
        vol = returns.rolling(126, min_periods=100).std()
        momentum = self.close.shift(21) / self.close.shift(252) - 1
        self.liquidity = dollars.rolling(63, min_periods=40).median()
        self.scores = {
            "mom12_1": momentum,
            "mom6_1": self.close.shift(21) / self.close.shift(126) - 1,
            "high52": self.close / self.close.rolling(252).max(),
            "trend": self.close / self.close.rolling(200).mean(),
            "lowvol": -vol,
            "momvol": momentum / vol,
            "reversal": -(self.close / self.close.shift(21) - 1),
        }
        self.risk_on = self.spy["close"] > self.spy["close"].rolling(200).mean()
        # Decide on the last close of a month, trade at the next open.
        months = days.tz_localize(None).to_period("M")
        self.trades: dict[pd.Timestamp, pd.Timestamp] = {}
        for i in range(len(days) - 1):
            if months[i] != months[i + 1] and days[i + 1] >= self.days[0]:
                self.trades[days[i + 1]] = days[i]
        self.members = {
            d: list(universe(stocks, (d + pd.Timedelta(days=1)).strftime("%Y-%m-%d")).symbols)
            for d in self.trades.values()
        }

    def picks(self, v: Variant, day: pd.Timestamp, rng: np.random.Generator | None) -> list[str]:
        if v.filtered and not self.risk_on.loc[day]:
            return []
        names = self.members[day]  # most traded first
        if v.liquid:
            names = names[: v.liquid]
        if v.signal == "pool":
            return names
        if rng is not None:
            return list(rng.choice(names, size=min(v.count, len(names)), replace=False))
        score = self.scores[v.signal].loc[day, names].dropna()
        return list(score.sort_values(ascending=False, kind="stable").index[: v.count])

    def run(self, v: Variant, *, gross: float = 1.0, seed: int | None = None) -> pd.Series:
        rng = None if seed is None else np.random.default_rng(seed)
        columns = {s: i for i, s in enumerate(self.close.columns)}
        close = self.close.to_numpy()
        opens = self.open.to_numpy()
        rows = {d: i for i, d in enumerate(self.close.index)}
        shares = np.zeros(len(columns))
        cash, equity = 1.0, []
        for day in self.days:
            i = rows[day]
            if day in self.trades:
                held = np.nan_to_num(shares * opens[i])
                total = cash + held.sum()
                target = np.zeros(len(columns))
                names = self.picks(v, self.trades[day], rng)
                if names:
                    target[[columns[s] for s in names]] = total * gross / len(names)
                cost = COST * np.abs(target - held).sum()
                shares = np.divide(target, opens[i], out=np.zeros_like(target), where=target > 0)
                cash = total - target.sum() - cost
            equity.append(cash + np.nansum(shares * close[i]))
        return pd.Series(equity, index=self.days)


def spy_hold(w: Window) -> pd.Series:
    prices = w.spy.loc[w.days]
    return prices["close"] / prices["open"].iloc[0] * (1 - COST)


def stats(equity: pd.Series) -> tuple[float, float, float]:
    """CAGR, Sharpe (over zero) and worst drawdown of an equity curve starting at 1."""
    full = pd.concat([pd.Series([1.0]), equity.reset_index(drop=True)], ignore_index=True)
    r = full.pct_change().dropna()
    years = len(r) / 252
    cagr = full.iloc[-1] ** (1 / years) - 1
    sharpe = r.mean() / r.std() * np.sqrt(252) if r.std() > 0 else 0.0
    return float(cagr), float(sharpe), float((full / full.cummax() - 1).min())


def table(windows: dict[str, Window], variants: list[Variant]) -> pd.DataFrame:
    rows = {}
    for label, curve in [("SPY", None), *[(v.name, v) for v in variants]]:
        row: dict[str, float] = {}
        for key, w in windows.items():
            cagr, sharpe, dd = stats(spy_hold(w) if curve is None else w.run(curve))
            row |= {f"{key} cagr": cagr, f"{key} sharpe": sharpe, f"{key} maxdd": dd}
        rows[label] = row
    return pd.DataFrame(rows).T


def tune() -> None:
    windows = {k: Window(*v) for k, v in TUNE.items()}
    out = table(windows, POOLS + GRID)
    cols = [f"{k} sharpe" for k in windows]
    out["worst"] = out[cols].min(axis=1)
    pd.set_option("display.width", 200)
    print(out.sort_values("worst", ascending=False).round(3).to_string())
    beats = out.loc[[v.name for v in GRID]]
    for c in cols:
        beats = beats[(beats[c] > out.loc["SPY", c]) & (beats[c] > out.loc["pool", c])]
    print(f"\n{len(GRID)} rule variants, {len(beats)} beat SPY and the pool in both windows")
    if len(beats):
        print("candidate:", beats["worst"].idxmax())
    for count in (10, 30):
        for key, w in windows.items():
            for filtered in (False, True):
                v = Variant("random", count, filtered=filtered)
                drawn = [stats(w.run(v, seed=s))[1] for s in range(100)]
                print(f"{v.name}, {key}: Sharpe 5/50/95% =",
                      np.percentile(drawn, [5, 50, 95]).round(2))


def holdout(name: str) -> None:
    v = next(x for x in GRID if x.name == name)
    windows = {k: Window(*args) for k, args in HOLDOUT.items()}
    controls = [Variant("pool"), Variant("pool", filtered=True)]
    print(table(windows, [*controls, v]).T.round(3).to_string())
    for key, w in windows.items():
        random = Variant("random", v.count, v.liquid, v.filtered)
        drawn = [stats(w.run(random, seed=s))[1] for s in range(100)]
        print(f"{random.name}, {key}: Sharpe 5/50/95% =",
              np.percentile(drawn, [5, 50, 95]).round(2))
        print(f"{name} at 60% invested, {key}: cagr/sharpe/maxdd",
              np.round(stats(w.run(v, gross=0.6)), 3))


if __name__ == "__main__":
    if sys.argv[1:] == ["tune"]:
        tune()
    elif len(sys.argv) == 3 and sys.argv[1] == "holdout":
        holdout(sys.argv[2])
    else:
        sys.exit(__doc__)
