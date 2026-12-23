"""
Try to break the dip-buying rule: same rule, years and markets it was never run on.

IBS: buy when the close is in the bottom fifth of the day's range, sell when it
is in the top fifth. Nothing is tuned here. The list of markets and years
(``CELLS``) and the pass rule were written to bench/holdout-log.md before the
first run:

    a cell works if, at 7 bps a side and filled at the signal close, it beats UK
    Bank Rate in pounds AND fewer than 5% of random timings with the same
    holding lengths do as well. The rule survives if 8 of the 12 cells work.

Prices are Yahoo chart JSON files and a daily currency-per-dollar CSV
(github.com/datasets/exchange-rates), kept outside the repo. Idle cash earns
T-bills (US), Bank Rate (London) or nothing (Germany, Japan).

    python scripts/dip_break_study.py --data DIR
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from urllib.parse import quote

import click
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

_spec = importlib.util.spec_from_file_location("close_fill_study",
                                               ROOT / "scripts" / "close_fill_study.py")
assert _spec and _spec.loader
cf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cf)
rr = cf.rr

CELLS = (("SPY", "1993-03-01", "2000-12-31"), ("SPY", "2001-01-01", "2004-12-31"),
         ("QQQ", "1999-04-01", "2004-12-31"), ("^FTSE", "1993-01-01", "2007-12-31"),
         ("^FTSE", "2008-01-01", "2022-12-31"), ("ISF.L", "2009-02-01", "2022-12-31"),
         ("^GDAXI", "1999-02-01", "2007-12-31"), ("^GDAXI", "2008-01-01", "2022-12-31"),
         ("EXS1.DE", "2009-02-01", "2022-12-31"), ("^N225", "1993-01-01", "2007-12-31"),
         ("^N225", "2008-01-01", "2022-12-31"), ("1321.T", "2009-02-01", "2022-12-31"))
CURRENCY = {"USD": "United States", "GBP": "United Kingdom", "GBp": "United Kingdom",
            "EUR": "Euro", "JPY": "Japan"}
TRIALS = 2000

# Bank Rate before the table in close_fill_study.py (Bank of England's history).
EARLIER = {"1993-01-26": 5.88, "1993-11-23": 5.38, "1994-02-08": 5.13, "1994-09-12": 5.63,
           "1994-12-07": 6.13, "1995-02-02": 6.63, "1995-12-13": 6.38, "1996-01-18": 6.13,
           "1996-03-08": 5.94, "1996-06-06": 5.69, "1996-10-30": 5.94, "1997-05-06": 6.25,
           "1997-06-06": 6.50, "1997-07-10": 6.75, "1997-08-07": 7.00, "1997-11-06": 7.25,
           "1998-06-04": 7.50, "1998-10-08": 7.25, "1998-11-05": 6.75, "1998-12-10": 6.25,
           "1999-01-07": 6.00, "1999-02-04": 5.50, "1999-04-08": 5.25, "1999-06-10": 5.00,
           "1999-09-08": 5.25, "1999-11-04": 5.50, "2000-01-13": 5.75, "2000-02-10": 6.00,
           "2001-02-08": 5.75, "2001-04-05": 5.50, "2001-05-10": 5.25, "2001-08-02": 5.00,
           "2001-09-18": 4.75, "2001-10-04": 4.50, "2001-11-08": 4.00, "2003-02-06": 3.75,
           "2003-07-10": 3.50, "2003-11-06": 3.75, "2004-02-05": 4.00, "2004-05-06": 4.25,
           "2004-06-10": 4.50}
cf.BANK_RATE.update(EARLIER)


def prices(folder: Path, symbol: str) -> tuple[pd.DataFrame, str]:
    """Daily high, low and close, adjusted for dividends; and the currency."""
    path = folder / f"{quote(symbol)}.json"
    x = json.loads(path.read_text(encoding="utf-8"))["chart"]["result"][0]
    index = pd.to_datetime(x["timestamp"], unit="s", utc=True)
    index = (index + pd.Timedelta(seconds=x["meta"]["gmtoffset"])).normalize()
    df = pd.DataFrame(x["indicators"]["quote"][0], index=index)[["high", "low", "close"]]
    adjusted = pd.Series(x["indicators"]["adjclose"][0]["adjclose"], index=index, dtype=float)
    # Yahoo's adjusted series for 1321.T goes negative; use the raw prices there
    # (dividends left out, for the rule and for holding alike).
    if not (adjusted.dropna() > 0).all():
        adjusted = df["close"]
    df = df.astype(float).mul(adjusted / df["close"].astype(float), axis=0).dropna()
    df = df[~df.index.duplicated()]
    # A one-day jump that reverses is a units slip in the feed, not a price.
    r = df["close"].pct_change()
    glitch = (r.abs() > 0.2) & (df["close"].pct_change().shift(-1).abs() > 0.2)
    return df[~glitch], x["meta"]["currency"]


def pounds_per(folder: Path, currency: str, index: pd.DatetimeIndex) -> pd.Series:
    fx = pd.read_csv(folder / "daily.csv", parse_dates=["Date"])

    def per_dollar(country: str) -> pd.Series:
        s = fx[fx["Country"] == country].set_index("Date")["Exchange rate"]
        s.index = s.index.tz_localize("UTC")
        return s.reindex(index, method="ffill")

    gbp = per_dollar("United Kingdom")
    if CURRENCY[currency] == "United Kingdom":
        return pd.Series(1.0, index=index)
    return gbp if currency == "USD" else gbp / per_dollar(CURRENCY[currency])


def shuffled(weight: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """The same holding spells and gaps, in a random order."""
    edges = np.flatnonzero(np.diff(weight)) + 1
    lengths = np.diff(np.r_[0, edges, len(weight)])
    values = weight[np.r_[0, edges]]
    for v in (0.0, 1.0):
        at = np.flatnonzero(values == v)
        lengths[at] = rng.permutation(lengths[at])
    return np.repeat(values, lengths)


def sharpe(weight: np.ndarray, ret: np.ndarray, idle: np.ndarray, cost: float) -> float:
    traded = np.abs(np.diff(weight, prepend=0.0))
    excess = weight * (ret - idle) - traded * cost
    return float(excess.mean() / excess.std()) if excess.std() else 0.0


@click.command()
@click.option("--data", "folder", type=click.Path(path_type=Path, exists=True), required=True)
def main(folder: Path) -> None:
    rng = np.random.default_rng(1)
    worked = {0: 0, 1: 0}
    print("£ a year at 7 bps (2 bps in brackets) | Bank Rate | buy and hold | worst drop | "
          "luck p (share of random timings as good)")
    for symbol, start, end in CELLS:
        df, currency = prices(folder, symbol)
        idx = df.loc[start:end].index
        ret = df["close"].pct_change().fillna(0.0)
        if currency == "USD":
            idle = rr._aw.risk_free(df.index)
        elif currency.upper() == "GBP":
            idle = cf.uk_cash(df.index).fillna(0.0)
        else:
            idle = pd.Series(0.0, index=df.index)
        fx = pounds_per(folder, currency, df.index)
        cash = cf.uk_cash(idx)
        bank = float((1 + cash).prod() ** (252 / len(idx)) - 1)
        signal = rr.PRICE_RULES[cf.RULES[0]](df)

        def in_gbp(r: pd.Series, idx: pd.DatetimeIndex = idx, fx: pd.Series = fx,
                   cash: pd.Series = cash) -> dict[str, float]:
            return rr._aw.figures(cf.in_pounds(r, fx).loc[idx], cash)

        hold = in_gbp(ret)
        print(f"\n{symbol} {start[:4]}-{end[:4]}: bank {bank:.1%}, hold {hold['cagr']:+.1%} "
              f"(drop {hold['max_dd']:.0%}), in the market {signal.loc[idx].mean():.0%}")
        for lag, name in ((0, "at signal close"), (1, "a day later")):
            held = signal.shift(1 + lag).fillna(0.0)
            f7 = in_gbp(rr.net(held, ret, idle, 7e-4))
            f2 = in_gbp(rr.net(held, ret, idle, 2e-4))
            args = (ret.loc[idx].to_numpy(), idle.loc[idx].to_numpy(), 7e-4)
            w = held.loc[idx].to_numpy()
            mine = sharpe(w, *args)
            luck = (1 + sum(sharpe(shuffled(w, rng), *args) >= mine
                            for _ in range(TRIALS))) / (1 + TRIALS)
            ok = f7["cagr"] > bank and luck < 0.05
            worked[lag] += ok
            print(f"  {name:16s} {f7['cagr']:+7.1%} ({f2['cagr']:+.1%})  drop {f7['max_dd']:5.0%}"
                  f"  p {luck:.3f}  {'works' if ok else '-'}")
    print(f"\nat the signal close: {worked[0]} of {len(CELLS)} work; "
          f"a day later: {worked[1]} of {len(CELLS)}")


if __name__ == "__main__":
    main()
