"""Can a $1,000 account trade whole shares only? (research-log W-01, tuning years)

    TRADING_CORPUS_DIR=... python research/experiments/universe/whole_shares.py \
        --cache /somewhere/outside/the/repo/raw.csv --out results.json

The corpus prices are adjusted for splits and dividends, so they understate what
one share cost at the time. ``--cache`` holds Yahoo's unadjusted history (built
on the first run; never commit it). Each day's ``real / adjusted`` factor turns
an engine order into real shares, which are rounded down.

Names Yahoo no longer has (mostly companies since bought or closed) are left out
of the pools, which flatters the cheap lists against today's AAPL,MSFT.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from statistics import median
from typing import Any

import pandas as pd
from loguru import logger

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "src"))

from trading_ai.core.models import Order, OrderSide, OrderStatus  # noqa: E402
from trading_ai.research.arena import engine as arena  # noqa: E402
from trading_ai.research.arena.candidates import BUILTINS  # noqa: E402
from trading_ai.research.arena.scoring import score  # noqa: E402
from trading_ai.research.arena.suites import Window  # noqa: E402
from trading_ai.research.data import load, universe  # noqa: E402
from trading_ai.sim.backtest import round_trips  # noqa: E402
from trading_ai.sim.broker import SimBroker  # noqa: E402

ACCOUNT = 1_000.0
TODAY = ("AAPL", "MSFT")
POOL = 100          # most traded index members at the start of each period
SIZE = 8            # names in a list
RANDOM_LISTS = 16
PERIODS = (("2006-08", "2006-03-01", "2008-12-31", "2005"),
           ("2020-22", "2020-02-03", "2022-12-30", "2019"))


def fetch(cache: Path) -> dict[str, pd.DataFrame]:
    """Yahoo's split-adjusted close, dividend-adjusted close and splits."""
    if cache.exists():
        table = pd.read_csv(cache, index_col=0, parse_dates=True)
        return {str(s): frame.drop(columns="symbol") for s, frame in table.groupby("symbol")}
    import yfinance as yf

    names = set(TODAY)
    for _, start, _, group in PERIODS:
        names |= set(universe(f"stocks_{group}", start, POOL).symbols)
    raw: dict[str, pd.DataFrame] = {}
    for symbol in sorted(names):
        history = yf.Ticker(symbol.replace(".", "-")).history(
            start="2004-01-01", auto_adjust=False, actions=True)
        if len(history):
            history.index = history.index.tz_localize(None).normalize()
            raw[symbol] = history[["Close", "Adj Close", "Stock Splits"]]
    pd.concat(f.assign(symbol=s) for s, f in raw.items()).to_csv(cache)
    return raw


def real_close(history: pd.DataFrame) -> pd.Series:
    """What one share cost each day: undo every split made after that day."""
    splits = history["Stock Splits"].replace(0, 1.0)
    later = splits.iloc[::-1].cumprod().iloc[::-1].shift(-1).fillna(1.0)
    return history["Close"] * later


def pool(raw: dict[str, pd.DataFrame], period: tuple[str, str, str, str]
         ) -> tuple[list[str], dict[str, float], dict[str, pd.Series]]:
    """Names in order of trading, their price before the start, and daily factors."""
    _, start, end, group = period
    names = list(universe(f"stocks_{group}", start, POOL).symbols)
    stored = load(f"stocks_{group}", sorted({*TODAY, *(s for s in names if s in raw)}))
    factors: dict[str, pd.Series] = {}
    for symbol, frame in stored.items():
        close = frame["close"].copy()
        close.index = close.index.tz_localize(None).normalize()
        theirs = raw[symbol]["Adj Close"].reindex(close.index)
        both = pd.concat([close.pct_change(), theirs.pct_change()], axis=1).loc[:end].dropna()
        # A reused ticker or too little history: not the same company.
        if len(both) > 100 and both.corr().iloc[0, 1] > 0.9:
            factors[symbol] = (real_close(raw[symbol]).reindex(close.index) / close).ffill().bfill()
    price = {}
    for symbol in names:
        if symbol in factors:
            real = real_close(raw[symbol])
            price[symbol] = float(real[real.index < pd.Timestamp(start)].iloc[-1])
    return [s for s in names if s in price], price, factors


def variants(order: list[str], price: dict[str, float]) -> list[tuple[str, tuple[str, ...], bool]]:
    """(label, symbols, whole shares only)."""
    cheap = [s for s in order if price[s] <= 75]
    out = [("today, part shares", TODAY, False), ("today, whole shares", TODAY, True),
           ("$75 list, whole shares", tuple(cheap[:SIZE]), True),
           ("$37.50 list, whole shares", tuple([s for s in order if price[s] <= 37.5][:SIZE]), True),
           ("$75 list, part shares", tuple(cheap[:SIZE]), False)]
    rng = random.Random(2026)
    out += [(f"random{i:02d}", tuple(sorted(rng.sample(sorted(cheap), SIZE))), True)
            for i in range(RANDOM_LISTS)]
    return out


def whole_shares(factors: dict[str, pd.Series], whole: bool, seen: dict[str, Any]) -> None:
    """Round each buy down to whole real shares (when ``whole``) and count the cost."""
    original = SimBroker.submit_order

    def submit(self: SimBroker, order: Order) -> Order:
        if order.side != OrderSide.BUY:
            return original(self, order)
        mark = self._exec.get(order.symbol, self._prices.get(order.symbol))
        asked = float(order.quantity)
        seen["buys"] += 1
        seen["asked"] += asked * mark
        seen["share_of_account"].append(asked * mark / self._calculate_equity())
        if whole:
            day = pd.Timestamp(self._clock().date())  # type: ignore[misc]
            factor = float(factors[order.symbol].loc[:day].iloc[-1])
            order.quantity = math.floor(asked / factor + 1e-9) * factor
            if order.quantity <= 0:
                seen["skipped"] += 1
                order.status = OrderStatus.REJECTED
                order.submitted_at = self._clock()  # type: ignore[misc]
                if self.on_submit is not None:
                    self.on_submit(order)
                return order
        seen["got"] += float(order.quantity) * mark
        return original(self, order)

    SimBroker.submit_order = submit  # type: ignore[method-assign]


def one(job: tuple[str, tuple[str, ...], bool, tuple[str, str, str, str],
                   dict[str, pd.Series]]) -> dict[str, Any]:
    label, symbols, whole, period, factors = job
    logger.remove()
    arena.CAPITAL = ACCOUNT
    seen: dict[str, Any] = {"buys": 0, "skipped": 0, "asked": 0.0, "got": 0.0,
                            "share_of_account": []}
    original = SimBroker.submit_order
    whole_shares(factors, whole, seen)
    name, start, end, group = period
    try:
        run = arena.run_window(Window(name, start, end, symbols, f"corpus:stocks_{group}"),
                               BUILTINS["champion"])
    finally:
        SimBroker.submit_order = original  # type: ignore[method-assign]
    s = score(run)
    years = (pd.Timestamp(end) - pd.Timestamp(start)).days / 365.25
    total = float(run.equity.iloc[-1] / ACCOUNT)
    return {
        "variant": label, "period": name, "symbols": list(symbols),
        "cagr": total ** (1 / years) - 1, "sharpe": s["sharpe"], "max_dd": s["max_drawdown"],
        "exposure": s["exposure"], "trades": len(round_trips(run.orders)),
        "buys": seen["buys"], "skipped": seen["skipped"],
        "money_bought": seen["got"] / seen["asked"] if seen["asked"] else 0.0,
        "median_order_share": median(seen["share_of_account"]) if seen["buys"] else None,
        "errors": len(run.errors),
    }


def judge(rows: list[dict[str, Any]]) -> None:
    """Apply the W-01 pass marks to both candidate lists."""
    by = {(r["variant"], r["period"]): r for r in rows}
    names = [p[0] for p in PERIODS]

    def mean(v: str) -> float:
        return sum(by[v, p]["sharpe"] for p in names) / len(names)

    for name in ("$75 list, whole shares", "$37.50 list, whole shares"):
        today = "today, part shares"
        marks = {
            "makes money": all(by[name, p]["cagr"] > 0 for p in names),
            "sharpe": all(by[name, p]["sharpe"] >= by[today, p]["sharpe"] for p in names),
            "fall": all(abs(by[name, p]["max_dd"]) <= abs(by[today, p]["max_dd"]) + 0.01
                        for p in names),
            "rounding": all(by[name, p]["skipped"] <= 0.1 * by[name, p]["buys"] for p in names),
        }
        beaten = sum(mean(name) > mean(f"random{i:02d}") for i in range(RANDOM_LISTS))
        print(name, marks, f"beats {beaten}/{RANDOM_LISTS} random")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--cache", required=True, type=Path, help="Yahoo history CSV, built if missing")
    ap.add_argument("--out", required=True, type=Path)
    a = ap.parse_args()
    raw = fetch(a.cache)
    jobs = []
    for period in PERIODS:
        order, price, factors = pool(raw, period)
        print(f"{period[0]}: {len(order)} of {POOL} priced, "
              f"{sum(p <= 75 for p in price.values())} at $75 or less, "
              f"{sum(p <= 37.5 for p in price.values())} at $37.50 or less")
        for label, symbols, whole in variants(order, price):
            jobs.append((label, symbols, whole, period, {s: factors[s] for s in symbols}))
    rows = []
    with ProcessPoolExecutor(max_workers=4) as workers:
        for r in workers.map(one, jobs):
            rows.append(r)
            a.out.write_text(json.dumps(rows, indent=1), encoding="utf-8")
            print(f"{r['variant']:27s}{r['period']:9s}{r['cagr']:+7.2%}{r['sharpe']:7.2f}"
                  f"{r['max_dd']:7.1%}{r['exposure']:5.0%} trades {r['trades']:4d} "
                  f"skipped {r['skipped']:4d}/{r['buys']:4d} bought {r['money_bought']:4.0%} "
                  f"order {r['median_order_share'] or 0:5.1%} errors {r['errors']}", flush=True)
    judge(rows)


if __name__ == "__main__":
    main()
