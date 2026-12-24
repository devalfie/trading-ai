"""The engine on a list against just holding that list at the same risk (research-log U-05).

    TRADING_CORPUS_DIR=... python research/experiments/universe/hold.py --results study.json \
        --irx IRX.pkl

Needs the JSON that ``study.py`` wrote (its daily equity). Dollar returns over US cash.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[2] / "src")]

import study  # noqa: E402

from trading_ai.research.data import load  # noqa: E402
from trading_ai.research.forward.controls import worst_fall  # noqa: E402

# The paper account's T-bill sweep (portfolio/cash_sweep.py): 5% of equity is never swept,
# 2 bps on each change of the swept amount; the fund's yearly fee is taken as 0.09%.
RESERVE, COST, FEE = 0.05, 0.0002, 0.0009


def sweep(invested: pd.Series, rate: pd.Series) -> pd.Series:
    """Daily income on an account whose share ``invested`` was in the market the day before."""
    swept = (1 - RESERVE - invested).clip(lower=0)
    return swept * rate - swept.diff().abs().fillna(swept.iloc[0]) * COST


def held_at_same_fall(held: pd.Series, rate: pd.Series, target: float) -> tuple[float, pd.Series]:
    """The share of the basket, spare cash swept, whose deepest fall is ``target``."""
    low, high = 0.0, 1.0
    for _ in range(40):
        mid = (low + high) / 2
        x = mid * held + sweep(pd.Series(mid, index=held.index), rate)
        low, high = (low, mid) if worst_fall(x.to_numpy()) < target else (mid, high)
    return low, low * held + sweep(pd.Series(low, index=held.index), rate)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--results", required=True)
    ap.add_argument("--irx", required=True)
    ap.add_argument("--all", action="store_true", help="every list in the file, not multi8 only")
    a = ap.parse_args()
    # Trusted input only: a pickle this project wrote from public ^IRX closes.
    irx = pd.read_pickle(a.irx)["close"]
    irx.index = irx.index.tz_localize(None).normalize()
    groups = {p[0]: p[3] for p in study.PERIODS}
    ahead: dict[str, list[float]] = {}
    for row in json.loads(Path(a.results).read_text(encoding="utf-8")):
        name = row["variant"]
        if not a.all and name != "multi8":
            continue
        days = pd.DatetimeIndex(row["daily"]["date"])
        engine = pd.Series(row["daily"]["equity"], index=days).pct_change().dropna()
        kind = "stocks" if name.startswith("tech2") else "etf"
        frames = load(f"{kind}_{groups[row['period']]}", row["symbols"])
        close = pd.DataFrame({s: df["close"].set_axis(df.index.tz_localize(None).normalize())
                              for s, df in frames.items()})
        held = close.pct_change(fill_method=None).reindex(engine.index).mean(axis=1)
        gap = days.to_series().diff().dt.days.iloc[1:]
        cash = (irx.reindex(days, method="ffill").iloc[1:] / 100 * gap / 365).set_axis(engine.index)
        # Both accounts sweep their spare cash on the same terms.
        rate = cash - (FEE * gap / 365).set_axis(engine.index)
        invested = pd.Series(row["daily"]["invested"], index=days).shift().iloc[1:]
        trading, engine = engine, engine + sweep(invested.set_axis(engine.index), rate)
        weight, mix = held_at_same_fall(held.fillna(0.0), rate, worst_fall(engine.to_numpy()))
        years = (days[-1] - days[0]).days / 365.25
        out = [float(np.prod(1 + x) ** (1 / years) - 1) for x in (engine, mix, cash, trading)]
        if a.all:
            ahead.setdefault(name, []).append(out[0] - out[1])
            continue
        print(f"{row['period']}: engine {out[0]:+.2%} a year, {weight:.0%} held + cash "
              f"{out[1]:+.2%}, cash alone {out[2]:+.2%}, worst fall {worst_fall(mix.to_numpy()):.1%}; "
              f"engine without interest {out[3]:+.2%}, interest {out[0] - out[3]:+.2%}, "
              f"invested {invested.mean():.0%}")
    if a.all:
        rnd = {n: v for n, v in ahead.items() if n.startswith("random")}
        print({n: [round(x * 100, 2) for x in v] for n, v in ahead.items() if n not in rnd})
        print("random lists ahead in both periods:",
              sum(min(v) > 0 for v in rnd.values()), "of", len(rnd))
        for i in (0, 1):
            edge = sorted(v[i] for v in rnd.values())
            print(f"period {i + 1}: ahead on {sum(x > 0 for x in edge)}, median "
                  f"{(edge[11] + edge[12]) / 2:+.2%}, range {edge[0]:+.2%} to {edge[-1]:+.2%}")


if __name__ == "__main__":
    main()
