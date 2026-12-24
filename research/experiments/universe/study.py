"""Which markets should the engine trade by default? (tuning years only)

    TRADING_CORPUS_DIR=... python research/experiments/universe/study.py --fx gbp_per_usd.csv \
        --irx IRX.pkl --out results.json

The lists were written down before the first run. Each is replayed through the
live engine (``research.arena.engine``) on the same two windows, 2006-03..2008-12
and 2020-02..2022-12. 2009-2017 and the reserved 2023-26 prices are never traded.

Two pound figures, both as "points a year above Bank Rate":

* ``unhedged``: the US dollar account as it is, converted at the day's rate.
* ``hedged``: only what the trading added over US cash, on top of Bank Rate
  (what a sterling-hedged account whose idle cash earns Bank Rate would get).
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import pandas as pd
from loguru import logger

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "src"))

from trading_ai.research.arena.candidates import BUILTINS, Candidate  # noqa: E402
from trading_ai.research.arena.engine import CAPITAL, run_window  # noqa: E402
from trading_ai.research.arena.scoring import score  # noqa: E402
from trading_ai.research.arena.suites import ETF10, Window  # noqa: E402
from trading_ai.risk.risk_manager import RiskManager  # noqa: E402
from trading_ai.sim.backtest import round_trips  # noqa: E402

# Bank Rate changes over the two windows, per cent (bankofengland.co.uk, Bank Rate history).
_BANK = ("2005-08-04 4.5,2006-08-03 4.75,2006-11-09 5,2007-01-11 5.25,2007-05-10 5.5,"
         "2007-07-05 5.75,2007-12-06 5.5,2008-02-07 5.25,2008-04-10 5,2008-10-08 4.5,"
         "2008-11-06 3,2008-12-04 2,2009-01-08 1.5,2009-02-05 1,2009-03-05 0.5,2016-08-04 0.25,"
         "2017-11-02 0.5,2018-08-02 0.75,2020-03-11 0.25,2020-03-19 0.1,2021-12-16 0.25,"
         "2022-02-03 0.5,2022-03-17 0.75,2022-05-05 1,2022-06-16 1.25,2022-08-04 1.75,"
         "2022-09-22 2.25,2022-11-03 3,2022-12-15 3.5")


def bank_rate(days: pd.DatetimeIndex) -> pd.Series:
    table = pd.Series({pd.Timestamp(d): float(r) / 100
                       for d, r in (x.split() for x in _BANK.split(","))})
    return table.reindex(days, method="ffill")


SECTORS9 = ("XLB", "XLE", "XLF", "XLI", "XLK", "XLP", "XLU", "XLV", "XLY")
LISTS: dict[str, tuple[str, ...]] = {
    "tech2 (today)": ("AAPL", "MSFT"),
    "global4": ("SPY", "EFA", "IEF", "GLD"),
    "multi8": ("SPY", "EFA", "EEM", "IEF", "TLT", "GLD", "VNQ", "DBC"),
    "sectors9": SECTORS9,
    "sectors9+3": (*SECTORS9, "EFA", "IEF", "GLD"),
    "etf10": ETF10,
    "stocks20 (point in time)": (),
}
# (label, list, largest position in one broad ETF); None = the engine's default 7.5%.
VARIANTS: list[tuple[str, str, float | None]] = [
    *((name, name, None) for name in LISTS),
    ("global4, ETF cap 15%", "global4", 0.15),
    ("global4, ETF cap 30%", "global4", 0.30),
]
PERIODS = (("2006-08", "2006-03-01", "2008-12-31", "2005"),
           ("2020-22", "2020-02-03", "2022-12-30", "2019"))


def random_lists(n: int, size: int = 8, seed: int = 2026) -> dict[str, tuple[str, ...]]:
    """Luck check: ``n`` lists drawn at random from the ETFs both periods have."""
    from trading_ai.research.data import load

    pool = sorted(set(load("etf_2005")) & set(load("etf_2019")))
    rng = random.Random(seed)
    return {f"random{i:02d}": tuple(sorted(rng.sample(pool, size))) for i in range(n)}


def window(name: str, period: tuple[str, str, str, str]) -> Window:
    label, start, end, group = period
    if name.startswith("stocks20"):
        return Window(label, start, end, (), f"universe:stocks_{group}:{start}:20")
    kind = "stocks" if name.startswith("tech2") else "etf"
    symbols = LISTS[name] if name in LISTS else random_lists(int(name[6:]) + 1)[name]
    return Window(label, start, end, symbols, f"corpus:{kind}_{group}")


def count_binding() -> Counter[str]:
    """Count which ceiling was the tightest each time the risk manager sized an order."""
    seen: Counter[str] = Counter()
    original = RiskManager._rooms

    def rooms(self: RiskManager, *args: Any, **kwargs: Any) -> dict[str, float]:
        out = original(self, *args, **kwargs)
        seen["sized"] += 1
        seen[min(out, key=lambda k: out[k])] += 1
        return out

    RiskManager._rooms = rooms  # type: ignore[method-assign]
    return seen


def one(job: tuple[str, str, float | None, tuple[str, str, str, str], str, str]) -> dict[str, Any]:
    label, name, etf_cap, period, fx_path, irx_path = job
    logger.remove()
    binding = count_binding()
    env = {} if etf_cap is None else {"TRADING_MAX_ETF_POSITION_PCT": str(etf_cap)}
    champion = BUILTINS["champion"]
    run = run_window(window(name, period), Candidate(label, champion.strategies, env=env))
    equity = run.equity
    days = equity.index.tz_localize(None).normalize()

    # Share of the account invested at each close, rebuilt from the fills.
    qty = pd.DataFrame(0.0, index=equity.index, columns=list(run.tape))
    for o in run.orders:
        if o.status in ("filled", "partial") and o.price is not None:
            qty.loc[qty.index >= pd.Timestamp(o.time), o.symbol] += (
                o.quantity if o.side == "buy" else -o.quantity)
    closes = pd.DataFrame({s: df["close"] for s, df in run.tape.items()}).reindex(
        equity.index, method="ffill")
    invested = (qty * closes).sum(axis=1) / equity

    gap = days.to_series(index=equity.index).diff().dt.days.fillna(0)
    # Trusted input only: a pickle this project wrote from public ^IRX closes.
    irx = pd.read_pickle(irx_path)["close"]
    irx.index = irx.index.tz_localize(None).normalize()
    us_cash = irx.reindex(days, method="ffill").to_numpy() / 100 * gap / 365
    uk_cash = bank_rate(days).to_numpy() * gap / 365
    fx = pd.read_csv(fx_path, index_col="date", parse_dates=True)["gbp_per_usd"]
    rate = pd.Series(fx.reindex(days, method="ffill").to_numpy(), index=equity.index)

    ret = equity.pct_change().fillna(0)
    years = (days[-1] - days[0]).days / 365.25
    cagr = lambda r: float((1 + r).prod() ** (1 / years) - 1)  # noqa: E731
    bank = cagr(uk_cash)
    hedged = ret - invested.shift().fillna(0) * us_cash + uk_cash
    pounds = (1 + ret) * (rate / rate.shift()).fillna(1) - 1
    s = score(run)
    buys = Counter(o.symbol for o in run.orders if o.side == "buy" and o.status == "filled")
    return {
        "variant": label, "period": period[0], "symbols": sorted(run.tape),
        "cagr": s["cagr"], "sharpe": s["sharpe"], "max_dd": s["max_drawdown"],
        "exposure": s["exposure"], "trades": len(round_trips(run.orders)),
        "hedged_vs_bank": cagr(hedged) - bank, "unhedged_vs_bank": cagr(pounds) - bank,
        "final_equity": float(equity.iloc[-1] / CAPITAL - 1), "errors": len(run.errors),
        "binding": dict(binding), "buys": dict(buys),
        "profit_by_symbol": ({} if round_trips(run.orders).empty else
                             round_trips(run.orders).groupby("symbol").pnl.sum().round(0).to_dict()),
        "daily": {"date": [str(d.date()) for d in days], "equity": equity.round(2).tolist(),
                  "invested": invested.round(5).tolist()},
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--fx", required=True, help="CSV with date,gbp_per_usd")
    ap.add_argument("--irx", required=True, help="pickle of ^IRX daily closes")
    ap.add_argument("--out", required=True)
    ap.add_argument("--random", type=int, default=0,
                    help="run tech2, multi8 and this many random 8-ETF lists instead")
    a = ap.parse_args()
    variants = VARIANTS
    if a.random:
        variants = [v for v in VARIANTS if v[0] in ("tech2 (today)", "multi8")]
        variants += [(name, name, None) for name in random_lists(a.random)]
    jobs = [(label, name, cap, p, a.fx, a.irx) for label, name, cap in variants for p in PERIODS]
    with ProcessPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(one, jobs))
    Path(a.out).write_text(json.dumps(rows, indent=1), encoding="utf-8")
    print(f"{'variant':26s}{'period':9s}{'CAGR':>7s}{'Sharpe':>8s}{'fall':>7s}{'inv':>6s}"
          f"{'trades':>7s}{'hedged':>8s}{'unhedged':>9s}")
    for r in rows:
        print(f"{r['variant']:26s}{r['period']:9s}{r['cagr']:+7.2%}{r['sharpe']:8.2f}"
              f"{r['max_dd']:7.1%}{r['exposure']:6.0%}{r['trades']:7d}"
              f"{r['hedged_vs_bank']:+8.2%}{r['unhedged_vs_bank']:+9.2%}")


if __name__ == "__main__":
    main()
