"""
A year of today's engine on a $1,000 account, with what a small account pays.

Tuning years only. No commission (Alpaca charges none), ``--bps`` of spread and
slippage a side, sell-side regulatory fees rounded up to the cent, and the
dollar's move against the pound over each calendar year. Then: how big an account
would have to be for the engine's average year to pay the fixed costs given.

    python scripts/small_account_study.py --fx /mnt/project-files/research/profit/dips/daily.csv
"""

from __future__ import annotations

import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import click
import numpy as np
import pandas as pd
from loguru import logger

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from trading_ai.research.arena import engine as arena  # noqa: E402
from trading_ai.research.arena.candidates import load_candidate  # noqa: E402
from trading_ai.research.arena.suites import SUITES  # noqa: E402

CAPITAL = 1000.0
# SEC fee on the value sold, and FINRA's per-share fee on the shares sold.
SEC_RATE, PER_SHARE = 0.0000206, 0.000195
WINDOWS = {w.name: w for suite in ("tech4", "etf") for w in SUITES[suite].windows}


def replay(job: tuple[str, float]) -> list[dict]:
    """One window; a row per calendar year."""
    name, bps = job
    logger.remove()
    logger.add(sys.stderr, level="CRITICAL")
    arena.CAPITAL, arena.COMMISSION_BPS, arena.SLIPPAGE_BPS = CAPITAL, 0.0, bps
    run = arena.run_window(WINDOWS[name], load_candidate("champion"))
    equity = run.equity
    fees = pd.Series(0.0, index=equity.index)
    for o in run.orders:
        if o.status in ("filled", "partial") and o.side == "sell":
            when = pd.Timestamp(o.time)
            when = when if when.tzinfo else when.tz_localize("UTC")
            at = min(equity.index.searchsorted(when), len(equity) - 1)
            fees.iloc[at] += o.quantity * (o.price or 0.0) * SEC_RATE + o.quantity * PER_SHARE
    fees = np.ceil(fees * 100 - 1e-9) / 100          # charged daily, up to the cent
    net = equity - fees.cumsum()
    traded = {o.time.year for o in run.orders}
    rows, previous = [], CAPITAL
    for year, values in net.groupby(net.index.year):
        rows.append({"window": name, "year": year, "days": len(values),
                     "return": values.iloc[-1] / previous - 1,
                     "fees": float(fees[fees.index.year == year].sum()),
                     # A window that stopped trading for good (the loss breaker
                     # latched) has no more years to tell us about.
                     "traded": year in traded})
        previous = values.iloc[-1]
    return rows


def smallest(mean_return: float, conversion: float, years: int, fixed: float) -> float | None:
    """Account size at which ``mean_return`` covers converting in and out
    (``conversion`` each way, spread over ``years``) and ``fixed`` a year."""
    spare = mean_return - 2 * conversion / years
    return fixed / spare if spare > 0 else None


@click.command()
@click.option("--fx", "fx_file", type=click.Path(path_type=Path, exists=True), required=True)
@click.option("--bps", default=2.0, show_default=True, help="Spread and slippage a side.")
@click.option("--conversion", default=0.015, show_default=True, help="Currency cost each way.")
@click.option("--fixed", default=35.0, show_default=True,
              help="Running costs a year, e.g. an always-on laptop's electricity (assumed).")
def main(fx_file: Path, bps: float, conversion: float, fixed: float) -> None:
    with ProcessPoolExecutor(4) as pool:
        table = pd.DataFrame([r for rows in pool.map(replay, [(n, bps) for n in WINDOWS])
                              for r in rows])
    fx = pd.read_csv(fx_file, parse_dates=["Date"])
    pounds = fx[fx["Country"] == "United Kingdom"].set_index("Date")["Exchange rate"].dropna()
    by_year = pounds.groupby(pounds.index.year)
    move = by_year.last() / by_year.first() - 1          # what a dollar did in pounds
    full = table[(table["days"] >= 230) & table["traded"]].copy()
    full["dollar_in_pounds"] = full["year"].map(move)
    click.echo(full.to_string(index=False))
    r = full["return"]
    click.echo(f"\n{len(full)} account-years at ${CAPITAL:,.0f}, {bps:g} bps a side: "
               f"mean {r.mean():+.2%}, median {r.median():+.2%}, best {r.max():+.2%}, "
               f"worst {r.min():+.2%}, up {int((r > 0).sum())}; "
               f"fees ${full['fees'].mean():.2f} a year")
    click.echo(f"the dollar against the pound in those years: {full['dollar_in_pounds'].min():+.0%} "
               f"to {full['dollar_in_pounds'].max():+.0%}")
    best = full[full["window"] == "tech4"]["return"].mean()
    for label, mean in (("all windows", r.mean()), ("best window (tech4)", best)):
        for years in (1, 3, 5, 10):
            size = smallest(mean, conversion, years, fixed)
            need = f"${size:,.0f}" if size else "no size is enough"
            click.echo(f"{label}, money left in {years} years: {need}")


if __name__ == "__main__":
    main()
