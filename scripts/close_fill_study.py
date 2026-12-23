"""
Can dip buying be traded at the close it is decided on?

The two dip rules from ``real_records_study.py`` earn much more when filled at
the signal's own close than a day later. A live loop could get close to that by
deciding at 15:45 New York time and filling at the close. This measures it on
one-minute bars, SPY and QQQ, 2019-2022 (2018 is warm-up only).

The bars are pandas pickles of ``<SYM>_1m.pkl`` (UTC index, regular session);
they are not in the repo. Only load pickles this project made itself.

With ``--fx`` (a ``date,gbp_per_usd`` file) every figure is also given in pounds,
against UK Bank Rate. ``--holdout`` runs the one candidate (IBS, half SPY and half
QQQ, filled at the signal close) on daily bars for 2009-2017: log it in
bench/holdout-log.md first. No intraday prices go back that far, so it is the
best case for a 15:45 decision, not a test of one.

    python scripts/close_fill_study.py --bars DIR [--cost-bps 2] [--fx FILE]
    python scripts/close_fill_study.py --holdout --fx FILE
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import click
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

_spec = importlib.util.spec_from_file_location("real_records_study",
                                               ROOT / "scripts" / "real_records_study.py")
assert _spec and _spec.loader
rr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rr)

WINDOWS = (("2019-22", "2019-04-01", "2022-12-30"), ("2020-22", "2020-02-03", "2022-12-30"))
rr._aw.LATE_RF.setdefault(2018, 0.0194)      # the monthly series stops in November
RULES = ("ibs buy<0.2 sell>0.8", "rsi2<10, above 200d")


# UK Bank Rate from each date on (Bank of England's published history).
BANK_RATE = {"2004-08-05": 4.75, "2005-08-04": 4.50, "2006-08-03": 4.75, "2006-11-09": 5.00,
             "2007-01-11": 5.25, "2007-05-10": 5.50, "2007-07-05": 5.75, "2007-12-06": 5.50,
             "2008-02-07": 5.25, "2008-04-10": 5.00, "2008-10-08": 4.50, "2008-11-06": 3.00,
             "2008-12-04": 2.00, "2009-01-08": 1.50, "2009-02-05": 1.00, "2009-03-05": 0.50,
             "2016-08-04": 0.25, "2017-11-02": 0.50, "2018-08-02": 0.75, "2020-03-11": 0.25,
             "2020-03-19": 0.10, "2021-12-16": 0.25, "2022-02-03": 0.50, "2022-03-17": 0.75,
             "2022-05-05": 1.00, "2022-06-16": 1.25, "2022-08-04": 1.75, "2022-09-22": 2.25,
             "2022-11-03": 3.00, "2022-12-15": 3.50}


def in_pounds(r: pd.Series, fx: pd.Series) -> pd.Series:
    """A dollar account's daily returns as a pound holder sees them (unhedged)."""
    rate = fx.reindex(r.index, method="ffill")
    return (1 + r) * (rate / rate.shift(1)).fillna(1.0) - 1


def uk_cash(index: pd.DatetimeIndex) -> pd.Series:
    steps = pd.Series(BANK_RATE)
    steps.index = pd.to_datetime(steps.index, utc=True)
    steps = steps.sort_index()
    return steps.reindex(index, method="ffill") / 100 / 252


def read_fx(path: Path) -> pd.Series:
    fx = pd.read_csv(path, parse_dates=["date"], index_col="date")["gbp_per_usd"]
    fx.index = fx.index.tz_localize("UTC")
    return fx


def show(name: str, r: pd.Series, rf: pd.Series, idx: pd.DatetimeIndex,
         fx: pd.Series | None) -> None:
    f = rr._aw.figures(r.loc[idx], rf.loc[idx])
    line = f"{name:52s}{f['cagr']:+8.2%}{f['sharpe_over_bills']:7.2f}{f['max_dd']:8.1%}"
    if fx is not None:
        cash = uk_cash(r.index)
        g = rr._aw.figures(in_pounds(r, fx).loc[idx], cash.loc[idx])
        line += f"   | £ {g['cagr']:+8.2%}{g['sharpe_over_bills']:7.2f}{g['max_dd']:8.1%}"
    print(line)


def holdout(cost_bps: float, fx: pd.Series) -> None:
    tape = rr.load("etf_2005", ["SPY", "QQQ"])
    rf = rr._aw.risk_free(tape["SPY"].index)
    rows: dict[str, list[pd.Series]] = {}
    for df in tape.values():
        ret = df["close"].pct_change().fillna(0.0)
        w = rr.PRICE_RULES[RULES[0]](df)
        for name, held in (("candidate: filled at signal close", w.shift(1)),
                           ("same rule, a day later", w.shift(2))):
            rows.setdefault(name, []).append(rr.net(held.fillna(0.0), ret, rf, cost_bps / 10_000))
        rows.setdefault("buy and hold", []).append(ret)
    for label, start, end in rr.HOLDOUT:
        idx = tape["SPY"].loc[start:end].index
        cash = uk_cash(idx)
        print(f"\n== {label}   dollars vs T-bills | pounds vs Bank Rate "
              f"(Bank Rate averaged {cash.mean() * 252:.2%})")
        for name, pair in rows.items():
            show(name, (pair[0] + pair[1]) / 2, rf, idx, fx)


def sessions(minutes: pd.DataFrame, before_close: int) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Daily bars from the whole session, and as they looked ``before_close``
    minutes before it ended (half days end early, so count back from the last bar)."""
    day = minutes.index.tz_convert("America/New_York").normalize()
    how = {"open": "first", "high": "max", "low": "min", "close": "last"}
    full = minutes.groupby(day).agg(how)
    last = pd.Series(minutes.index, index=minutes.index).groupby(day).transform("max")
    early = minutes.index <= last - pd.Timedelta(minutes=before_close)
    return full, minutes[early].groupby(day[early]).agg(how).reindex(full.index).ffill()


def weights(full: pd.DataFrame, seen: pd.DataFrame, rule: str) -> pd.Series:
    """Share held after each day's close, when the day's own bar is ``seen``
    (earlier days are complete)."""
    close = seen["close"]
    past = full["close"].shift(1)
    if rule.startswith("ibs"):
        x = (close - seen["low"]) / (seen["high"] - seen["low"]).where(lambda r: r > 0)
        return rr.held(x < 0.2, x > 0.8)
    enter, leave = [], []
    for i in range(len(full)):
        series = pd.concat([full["close"].iloc[max(0, i - 260):i], close.iloc[i:i + 1]])
        enter.append(bool(rr.rsi(series, 2).iloc[-1] < 10
                          and len(series) >= 200 and close.iloc[i] > series.iloc[-200:].mean()))
        leave.append(bool(close.iloc[i] > (past.iloc[max(0, i - 3):i + 1].sum() + close.iloc[i])
                          / 5) if i >= 4 else False)
    return rr.held(pd.Series(enter, index=full.index), pd.Series(leave, index=full.index))


@click.command()
@click.option("--bars", type=click.Path(path_type=Path, exists=True))
@click.option("--cost-bps", default=2.0, show_default=True, help="per side")
@click.option("--fx", "fx_path", type=click.Path(path_type=Path, exists=True))
@click.option("--holdout", "run_holdout", is_flag=True)
def main(bars: Path | None, cost_bps: float, fx_path: Path | None, run_holdout: bool) -> None:
    fx = read_fx(fx_path) if fx_path else None
    if run_holdout:
        if fx is None:
            raise click.UsageError("--holdout needs --fx")
        print(f"cost {cost_bps:g} bps a side; CAGR / Sharpe over cash / max drawdown")
        holdout(cost_bps, fx)
        return
    if bars is None:
        raise click.UsageError("--bars is needed")
    print(f"cost {cost_bps:g} bps a side; CAGR / Sharpe over T-bills / max drawdown")
    for sym in ("SPY", "QQQ"):
        # A pickle can run code: these are files this project wrote itself.
        minutes = pd.read_pickle(bars / f"{sym}_1m.pkl")
        full, at_close = sessions(minutes, 0)
        _, early = sessions(minutes, 15)
        for frame in (full, at_close, early):
            frame.index = pd.DatetimeIndex(frame.index.date, tz="UTC")
        rf = rr._aw.risk_free(full.index)
        ret = full["close"].pct_change().fillna(0.0)
        for label, start, end in WINDOWS:
            idx = full.loc[start:end].index
            rows = {"buy and hold": ret}
            for rule in RULES:
                ideal = weights(full, at_close, rule)
                for name, w in (("at the signal close", ideal.shift(1)),
                                ("decide 15:45, fill close", weights(full, early, rule).shift(1)),
                                ("a day later (live now)", ideal.shift(2))):
                    rows[f"{rule} | {name}"] = rr.net(w.fillna(0.0), ret, rf, cost_bps / 10_000)
            print(f"\n== {sym} {label}")
            for name, r in rows.items():
                show(name, r, rf, idx, fx)


if __name__ == "__main__":
    main()
