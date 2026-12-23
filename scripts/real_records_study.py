"""
Published index-timing rules, after costs, against buy-and-hold SPY.

Calendar effects (turn of month, overnight, sell in May), short-term dip buying
(RSI-2, internal bar strength) and volatility-managed sizing. Every variant is
listed in ``rules`` and printed, including the losers. Tuning windows only:
this script never reads 2009-2017 or the vault.

``--grid`` tries every turn-of-month window (last 1-6 days, first 1-5) and
``--holdout`` runs the one candidate fixed from that grid (last 4 + first 2, the
best mean Sharpe over the two tuning windows) on 2009-2017. Log it in
bench/holdout-log.md before running it.

Fills: price rules decide on a day's close and trade at the NEXT close, which is
what the live daily schedule does (it decides on finished bars shortly before the
close). Calendar rules are known in advance, so they trade on the day itself.
Costs are per side on the value traded. Idle cash earns T-bills.

    python scripts/real_records_study.py [--cost-bps 7] [--lag 1]
"""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Callable
from pathlib import Path

import click
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from trading_ai.research.data import load  # noqa: E402

_spec = importlib.util.spec_from_file_location("all_weather_study",
                                               ROOT / "scripts" / "all_weather_study.py")
assert _spec and _spec.loader
_aw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_aw)

WINDOWS = (("2006-08", "etf_2005", "2006-03-01", "2008-12-31"),
           ("2020-22", "etf_2019", "2020-02-03", "2022-12-30"))


# ── rules: share of the account in SPY, using bars up to and including that day ──

def rsi(close: pd.Series, n: int) -> pd.Series:
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    down = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 * up / (up + down)


def held(enter: pd.Series, leave: pd.Series) -> pd.Series:
    """1 from an entry signal until the next exit signal, else 0."""
    state = pd.Series(np.nan, index=enter.index)
    state[leave] = 0.0
    state[enter] = 1.0
    return state.ffill().fillna(0.0)


def rsi2(df: pd.DataFrame, below: float, trend: bool = True) -> pd.Series:
    c = df["close"]
    enter = rsi(c, 2) < below
    if trend:
        enter &= c > c.rolling(200).mean()
    return held(enter, c > c.rolling(5).mean())


def ibs(df: pd.DataFrame, low: float, high: float) -> pd.Series:
    x = (df["close"] - df["low"]) / (df["high"] - df["low"]).replace(0, np.nan)
    return held(x < low, x > high)


def vol_managed(df: pd.DataFrame, target: float, trend: bool = False,
                band: float = 0.10) -> pd.Series:
    r = df["close"].pct_change()
    want = (target / (r.rolling(20).std() * np.sqrt(252))).clip(upper=1.0).fillna(0.0)
    if trend:
        want *= (df["close"] > df["close"].rolling(200).mean()).astype(float)
    out, have = [], 0.0
    for w in want:                       # trade only when the gap is worth it
        if abs(w - have) > band or (w == 0.0 and have):
            have = float(w)
        out.append(have)
    return pd.Series(out, index=df.index)


PRICE_RULES: dict[str, Callable[[pd.DataFrame], pd.Series]] = {
    "rsi2<10, above 200d": lambda d: rsi2(d, 10),
    "rsi2<5, above 200d": lambda d: rsi2(d, 5),
    "rsi2<10, no trend filter": lambda d: rsi2(d, 10, trend=False),
    "ibs buy<0.2 sell>0.8": lambda d: ibs(d, 0.2, 0.8),
    "vol target 10%": lambda d: vol_managed(d, 0.10),
    "vol target 15%": lambda d: vol_managed(d, 0.15),
    "vol target 10% + 200d trend": lambda d: vol_managed(d, 0.10, trend=True),
    "vol target 15% + 200d trend": lambda d: vol_managed(d, 0.15, trend=True),
}


def turn_of_month(index: pd.DatetimeIndex, last: int, first: int) -> pd.Series:
    """1 on the last ``last`` and first ``first`` trading days of each month.

    Counts days from the data, which matches the exchange calendar (known ahead).
    """
    month = pd.Series(index.strftime("%Y-%m"), index=index)
    day = month.groupby(month).cumcount()                  # 0 = first trading day
    left = month[::-1].groupby(month[::-1]).cumcount()[::-1]   # 0 = last trading day
    return ((day < first) | (left < last)).astype(float)


CANDIDATE = (4, 2)
HOLDOUT = (("2009-13", "2009-01-01", "2013-02-28"), ("2013-17", "2013-03-01", "2017-11-10"))


def calendar_rules(index: pd.DatetimeIndex) -> dict[str, pd.Series]:
    """Share held over each day's close-to-close return."""
    may_off = ~pd.Series(index.month, index=index).between(5, 10)
    return {
        "turn of month (last 1 + first 3)": turn_of_month(index, 1, 3),
        "turn of month (last 4 + first 3)": turn_of_month(index, 4, 3),
        "sell in May (hold Nov-Apr)": may_off.astype(float),
    }


# ── returns ─────────────────────────────────────────────────────

def net(weight: pd.Series, asset: pd.Series, rf: pd.Series, cost: float) -> pd.Series:
    """Daily return of holding ``weight`` over each day's ``asset`` return."""
    traded = weight.diff().abs().fillna(weight.abs())
    return weight * asset + (1 - weight) * rf - traded * cost


def evaluate(cost_bps: float, lag: int) -> dict[str, dict[str, dict[str, float]]]:
    cost = cost_bps / 10_000
    out: dict[str, dict[str, dict[str, float]]] = {}
    for label, group, start, end in WINDOWS:
        tape = load(group, ["SPY", "IEF"])
        df = tape["SPY"].loc[:end]
        closes = pd.DataFrame({s: tape[s]["close"].loc[:end] for s in ("SPY", "IEF")})
        idx = df.loc[start:].index
        rf = _aw.risk_free(df.index)
        ret = df["close"].pct_change().fillna(0.0)
        # Weight decided at close t trades at close t+lag and earns from the day after.
        rows = {n: net(f(df).shift(1 + lag).fillna(0.0), ret, rf, cost)
                for n, f in PRICE_RULES.items()}
        rows |= {n: net(w, ret, rf, cost) for n, w in calendar_rules(df.index).items()}
        night = (df["open"] / df["close"].shift(1) - 1).fillna(0.0)
        day = (df["close"] / df["open"] - 1).fillna(0.0)
        rows["overnight only (2 trades a day)"] = night + rf - 2 * cost
        rows["intraday only (2 trades a day)"] = day - 2 * cost
        rows["* buy and hold SPY"] = ret
        rows["* 60/40 SPY/IEF"] = _aw.sixty_forty(closes)
        rows["* T-bills"] = rf
        for name, r in rows.items():
            out.setdefault(name, {})[label] = _aw.figures(r.loc[idx], rf.loc[idx])
    return out


def grid(cost_bps: float) -> pd.DataFrame:
    """Mean Sharpe over T-bills across the tuning windows, per turn-of-month window."""
    scores = np.zeros((6, 5))
    for _, group, start, end in WINDOWS:
        df = load(group, ["SPY"])["SPY"].loc[:end]
        rf, ret = _aw.risk_free(df.index), df["close"].pct_change().fillna(0.0)
        idx = df.loc[start:].index
        for last in range(1, 7):
            for first in range(1, 6):
                r = net(turn_of_month(df.index, last, first), ret, rf, cost_bps / 10_000)
                scores[last - 1, first - 1] += _aw.figures(r.loc[idx], rf.loc[idx])[
                    "sharpe_over_bills"] / len(WINDOWS)
    return pd.DataFrame(scores, index=pd.Index(range(1, 7), name="last"),
                        columns=pd.Index(range(1, 6), name="first"))


def holdout(cost_bps: float) -> None:
    df = load("etf_2005", ["SPY"])["SPY"]
    rf, ret = _aw.risk_free(df.index), df["close"].pct_change().fillna(0.0)
    r = net(turn_of_month(df.index, *CANDIDATE), ret, rf, cost_bps / 10_000)
    for label, start, end in HOLDOUT:
        idx = df.loc[start:end].index
        for name, x in (("candidate", r), ("buy and hold SPY", ret), ("T-bills", rf)):
            f = _aw.figures(x.loc[idx], rf.loc[idx])
            print(f"{label} {name:18s}{f['cagr']:+8.2%}{f['sharpe_over_bills']:7.2f}"
                  f"{f['max_dd']:8.1%}")


@click.command()
@click.option("--cost-bps", default=7.0, show_default=True, help="per side")
@click.option("--lag", default=1, show_default=True,
              help="closes between a price signal and its trade")
@click.option("--grid", "show_grid", is_flag=True, help="turn-of-month windows")
@click.option("--holdout", "run_holdout", is_flag=True, help="the fixed candidate, 2009-2017")
def main(cost_bps: float, lag: int, show_grid: bool, run_holdout: bool) -> None:
    if show_grid:
        print(grid(cost_bps).round(2).to_string())
        return
    if run_holdout:
        holdout(cost_bps)
        return
    res = evaluate(cost_bps, lag)
    labels = [w[0] for w in WINDOWS]
    print(f"cost {cost_bps:g} bps a side, lag {lag}; CAGR / Sharpe over T-bills / max drawdown")
    print(f"{'':36s}" + "".join(f"{x:>26s}" for x in labels))
    for name, by in res.items():
        print(f"{name:36s}" + "".join(
            f"{by[x]['cagr']:+9.2%}{by[x]['sharpe_over_bills']:7.2f}{by[x]['max_dd']:9.1%} "
            for x in labels))
    print(f"{len(PRICE_RULES) + 3 + 2} variants tried (benchmarks marked * not counted)")


if __name__ == "__main__":
    main()
