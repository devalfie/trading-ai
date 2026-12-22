#!/usr/bin/env python
"""
The all-weather core against the live composite, T-bills, SPY and 60/40.

    python scripts/all_weather_study.py            # needs the price corpus

Tuning years only (swarm "Data windows"): 2006-03..2008-12 and 2020-02..2022-12.
Every candidate replays through the live engine with the live costs, and every
(candidate, window) is added to the arena trial ledger under suite "allweather".

T-bill returns are Ken French's monthly rate to 2018, then yearly averages.
"With sweep" adds what the paper T-bill sweep would pay on idle cash (5% kept
back, 0.15% a year fee). It is arithmetic on the replay, not an engine run.

Caps above 5% need a DecisionEngine option that does not exist yet; the study
sets the risk manager's cap directly. All other limits stay as shipped.
"""

from __future__ import annotations

import gzip
import io
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import click
import numpy as np
import pandas as pd
from loguru import logger

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import trading_ai.research.arena.engine as arena  # noqa: E402
from trading_ai.research.arena.candidates import Candidate, load_candidate  # noqa: E402
from trading_ai.research.arena.data import _wheel  # noqa: E402
from trading_ai.research.arena.ledger import Ledger  # noqa: E402
from trading_ai.research.arena.scoring import gross_exposure, score  # noqa: E402
from trading_ai.research.arena.suites import Window  # noqa: E402

SYMBOLS = ("SPY", "EFA", "EEM", "IEF", "TLT", "GLD", "DBC")   # fixed before any run
WINDOWS = (Window("2006_2008", "2006-03-01", "2008-12-31", SYMBOLS, "corpus:etf_2005"),
           Window("2020_2022", "2020-02-03", "2022-12-30", SYMBOLS, "corpus:etf_2019"))
CAPS = (0.05, 0.075, 0.10, 0.20)
LATE_RF = {2019: 0.0215, 2020: 0.0045, 2021: 0.0004, 2022: 0.0143}


def candidates() -> list[tuple[str, Candidate, float]]:
    def aw(name: str, **params: Any) -> Candidate:
        return Candidate(name, strategies=({"id": "all_weather", "kind": "all_weather",
                                            "mode": "live", "params": params},))
    rules: dict[str, dict[str, Any]] = {
        "sma200": {"rule": "sma"},
        "sma200_band2": {"rule": "sma", "exit_band": 0.02},
        "momentum12": {"rule": "momentum", "period": 252},
        "always_long": {"rule": "always"},                     # control, not a candidate
    }
    out = [(f"{n}@{c*100:g}%", aw(n, **p), c) for n, p in rules.items() for c in CAPS]
    out += [(f"sma{n}@10%", aw(f"sma{n}", rule="sma", period=n), 0.10) for n in (150, 250)]
    return [("champion@7.5%", load_candidate("champion"), 0.075), *out]


def one(job: tuple[str, Candidate, float, Window]) -> dict[str, Any]:
    name, cand, cap, window = job
    logger.remove()
    build = arena.engine_factory

    def factory(symbols: list[str], strategies: list[dict[str, Any]]) -> Any:
        inner = build(symbols, strategies)

        def make(broker: Any, clock: Any) -> Any:
            engine = inner(broker, clock)
            engine._risk._etf_pct = cap
            params = replace(engine._risk.params, max_position_size_pct=cap)
            engine._risk.params = engine._risk._sizer.params = params
            return engine
        return make

    arena.engine_factory = factory
    try:
        run = arena.run_window(window, cand)
    finally:
        arena.engine_factory = build
    return {"name": name, "window": window.name, "equity": run.equity,
            "exposure": gross_exposure(run), "score": score(run), "tape": run.tape,
            "config_hash": cand.config_hash()}


def risk_free(index: pd.DatetimeIndex) -> pd.Series:
    z = _wheel("arch")
    ff = pd.read_csv(io.BytesIO(gzip.decompress(
        z.read("arch/data/frenchdata/frenchdata.csv.gz"))))
    monthly = {int(d): r / 100 for d, r in zip(ff["Date"], ff["RF"], strict=True)}
    return pd.Series([monthly[t.year * 100 + t.month] / 21 if t.year * 100 + t.month in monthly
                      else LATE_RF[t.year] / 252 for t in index], index=index)


def sixty_forty(closes: pd.DataFrame) -> pd.Series:
    """Daily returns of 60% SPY / 40% IEF, rebalanced each month."""
    r = closes[["SPY", "IEF"]].pct_change().fillna(0.0)
    out, w = [], np.array([0.6, 0.4])
    month = None
    for t, row in zip(r.index, r.to_numpy(), strict=True):
        if (t.year, t.month) != month:
            month, w = (t.year, t.month), np.array([0.6, 0.4])
        out.append(float(w @ row))
        w = w * (1 + row)
        w = w / w.sum()
    return pd.Series(out, index=r.index)


def figures(r: pd.Series, rf: pd.Series) -> dict[str, float]:
    eq = (1 + r).cumprod()
    ex = r - rf
    return {"cagr": float(eq.iloc[-1] ** (252 / len(r)) - 1),
            "sharpe_over_bills": float(ex.mean() / ex.std() * np.sqrt(252)) if ex.std() else 0.0,
            "max_dd": float((eq / eq.cummax().clip(lower=1) - 1).min())}


@click.command()
@click.option("--jobs", default=4, show_default=True)
@click.option("--ledger/--no-ledger", default=True, show_default=True)
@click.option("--out", type=click.Path(path_type=Path), default=None, help="Write JSON here")
def main(jobs: int, ledger: bool, out: Path | None) -> None:
    logger.remove()
    work = [(n, c, cap, w) for w in WINDOWS for n, c, cap in candidates()]
    with ProcessPoolExecutor(jobs) as pool:
        results = list(pool.map(one, work))
    table: dict[str, dict[str, Any]] = {}
    for w in WINDOWS:
        rows = [x for x in results if x["window"] == w.name]
        idx = rows[0]["equity"].index
        rf = risk_free(idx)
        closes = pd.DataFrame({s: d["close"] for s, d in rows[0]["tape"].items()})
        for bench, r in (("T-bills", rf), ("SPY", closes["SPY"].pct_change().reindex(idx)),
                         ("60/40", sixty_forty(closes).reindex(idx))):
            table.setdefault(bench, {})[w.name] = {**figures(r.fillna(0.0), rf)}
        for x in rows:
            r = x["equity"].pct_change().fillna(x["equity"].iloc[0] / arena.CAPITAL - 1)
            idle = (1 - x["exposure"] - 0.05).clip(lower=0).shift(1).fillna(0.0)
            swept = figures(r + idle * (rf - 0.0015 / 252).clip(lower=0), rf)
            table.setdefault(x["name"], {})[w.name] = {
                **figures(r, rf), "swept": swept, "exposure": x["score"]["exposure"],
                "trades": x["score"]["trades"], "errors": x["score"]["errors"]}
    for w in WINDOWS:
        click.echo(f"\n== {w.name}  (Sharpe is of the return above T-bills)")
        click.echo(f"{'':20s}{'CAGR':>8s}{'Sharpe':>8s}{'maxDD':>8s}{'invest':>8s}{'trades':>7s}"
                   f" | with sweep: {'CAGR':>7s}{'Sharpe':>8s}{'maxDD':>8s}")
        for name, per in table.items():
            s = per[w.name]
            line = f"{name:20s}{s['cagr']:+8.2%}{s['sharpe_over_bills']:8.2f}{s['max_dd']:8.1%}"
            if "swept" in s:
                line += (f"{s['exposure']:8.0%}{s['trades']:7d} |             "
                         f"{s['swept']['cagr']:+7.2%}{s['swept']['sharpe_over_bills']:8.2f}"
                         f"{s['swept']['max_dd']:8.1%}")
            click.echo(line)
    if ledger:
        book = Ledger()
        now = datetime.now(UTC).isoformat(timespec="seconds")
        for x in results:
            book.append({"candidate": x["name"], "suite": "allweather", "window": x["window"],
                         "config_hash": x["config_hash"], "score": x["score"], "time": now})
        click.echo(f"\nadded {len(results)} trials to {book.path} (suite allweather)")
    if out:
        out.write_text(json.dumps(table, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
