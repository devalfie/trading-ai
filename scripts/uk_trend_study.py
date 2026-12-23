#!/usr/bin/env python
"""
The UK trend rule against cash, always holding, and random timing.

    python scripts/uk_trend_study.py --data data/uk --fetch   # once
    python scripts/uk_trend_study.py --data data/uk

Prices come from Yahoo and stay out of the repository. Nothing from 2023 on is
fetched or scored: those years are the project's reserved final test.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from trading_ai.research import uk_trend as uk  # noqa: E402

PERIODS = (("2011-07-01", "2013-02-28"), ("2013-03-01", "2017-11-30"),
           ("2018-01-01", "2019-12-31"), ("2020-02-01", "2022-12-31"))


def fetch(data: Path) -> None:
    import yfinance as yf

    data.mkdir(parents=True, exist_ok=True)
    for fund in uk.FUNDS:
        bars = yf.Ticker(fund).history(start="2004-01-01", end="2023-01-01", auto_adjust=True)
        if bars.empty:
            raise SystemExit(f"no data for {fund}")
        bars["Close"].to_csv(data / f"{fund}.csv", encoding="utf-8")
        time.sleep(2)     # go gently on a free service


def load(data: Path) -> pd.DataFrame:
    closes = {}
    for fund in uk.FUNDS:
        raw = pd.read_csv(data / f"{fund}.csv", index_col=0, encoding="utf-8")["Close"]
        raw.index = pd.to_datetime(raw.index.astype(str).str[:10])
        closes[fund] = uk.clean(raw)
    return pd.DataFrame(closes).sort_index().loc["2010-09-30":].ffill()


def line(name: str, s: dict[str, float]) -> str:
    return (f"  {name:28s}{s['cagr']:+6.1%} (cash {s['cash']:.1%}) worst {s['worst']:6.1%} "
            f"Sharpe over cash {s['sharpe']:+.2f} invested {s['invested']:.0%}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data", type=Path, default=Path("data/uk"))
    p.add_argument("--fetch", action="store_true")
    p.add_argument("--draws", type=int, default=2000)
    args = p.parse_args()
    if args.fetch:
        fetch(args.data)
    closes = load(args.data)
    rule = uk.signal_months(closes)
    always = closes.groupby(closes.index.to_period("M")).last().notna().astype(float)
    whole = ("2011-07-01", "2022-12-31")
    for start, end in (*PERIODS, whole):
        print(f"== {start[:7]} to {end[:7]}")
        for weight in (uk.WEIGHT, 2 * uk.WEIGHT):
            held_share = None
            for name, held in (("trend rule", rule), ("same funds, always held", always)):
                run = uk.backtest(closes, held, start, end, weight)
                s = uk.summary(run)
                held_share = held_share or s["invested"]
                print(line(f"{name}, {weight:.0%} each", s))
            # Always held, scaled to the time the rule is invested: same risk budget.
            run = uk.backtest(closes, always, start, end, held_share / len(uk.FUNDS))
            print(line("  held at the rule's size", uk.summary(run)))
        actual = uk.summary(uk.backtest(closes, rule, start, end))["sharpe"]
        fake = uk.random_timing(closes, rule, start, end, args.draws)
        print(f"  random timing: median {np.median(fake):+.2f}, 95th {np.quantile(fake, 0.95):+.2f}; "
              f"the rule {actual:+.2f} beats {np.mean(fake < actual):.0%} of {args.draws}")


if __name__ == "__main__":
    main()
