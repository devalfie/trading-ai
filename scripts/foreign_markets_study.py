"""
Today's engine, unchanged, on markets it was never tuned on.

UK, German and Japanese indices (1993-2008 and 2019-22) and funds listed there
(2019-22), one market per account, in pounds. Two questions per market: does it
beat holding the same market with the same worst fall, and does its choice of
*when* to be in beat the same holdings moved to random dates?

The pass rule was written to bench/holdout-log.md before the first run: at least
two of the three indices do both before 2009. (Written as 1991-2008; the Bank Rate table starts in 1993.)
German prices before the euro (1999) are counted with no currency move. Nothing is
tuned here.

    python scripts/foreign_markets_study.py --data /mnt/project-files/research/profit
"""

from __future__ import annotations

import importlib.util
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
from trading_ai.research.arena.scoring import gross_exposure  # noqa: E402
from trading_ai.research.arena.suites import Window  # noqa: E402


def _load(name: str):  # the earlier study's readers and Bank Rate history
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dips = _load("dip_break_study")

OLD = ("1993-02-01", "2008-12-31")  # Bank Rate table starts in 1993
NEW = ("2019-01-01", "2022-12-31")
INDICES = ("^FTSE", "^GDAXI", "^N225")
CELLS = [(s, OLD) for s in INDICES] + [(s, NEW) for s in INDICES] + [
    (s, NEW) for s in ("ISF.L", "EXS1.DE", "1321.T", "IGLT.L", "IGLS.L", "IUKP.L", "GBSP.L")]
TRIALS = 2000


def bars(data: Path, symbol: str) -> tuple[pd.DataFrame, str]:
    """Open, high, low, close, volume, adjusted for dividends; and the currency."""
    pkl = data / "uk" / f"{symbol}.pkl"
    if pkl.exists():
        df, currency = pd.read_pickle(pkl).rename(columns=str.lower), "GBP"
        df.index = pd.to_datetime([t.date() for t in df.index]).tz_localize("UTC")
    else:
        import json
        from urllib.parse import quote
        raw = json.loads((data / "dips" / f"{quote(symbol)}.json").read_text(encoding="utf-8"))
        x = raw["chart"]["result"][0]
        adjusted, currency = dips.prices(data / "dips", symbol)
        index = pd.to_datetime(x["timestamp"], unit="s", utc=True)
        index = (index + pd.Timedelta(seconds=x["meta"]["gmtoffset"])).normalize()
        q = pd.DataFrame(x["indicators"]["quote"][0], index=index)
        q = q[~q.index.duplicated()].reindex(adjusted.index)
        df = adjusted.copy()
        df["open"] = (q["open"] * adjusted["close"] / q["close"]).fillna(adjusted["close"])
        df["volume"] = q["volume"]
    df = df[["open", "high", "low", "close", "volume"]].astype(float).dropna(
        subset=["open", "high", "low", "close"])
    # An index can't be traded and Yahoo often gives it no volume; the funds that
    # track these are liquid, so the engine's volume check is let through.
    if symbol.startswith("^"):
        df["volume"] = 1e9
    return df, currency


def replay(job: tuple[str, str, str, str]) -> dict:
    data, symbol, start, end = job
    logger.remove()
    logger.add(sys.stderr, level="CRITICAL")
    df, currency = bars(Path(data), symbol)
    # 2009-17 is reserved for the bench holdouts: the later window starts afresh.
    tape = {symbol: df.loc["2017-12-01" if start >= "2019" else None:end]}
    arena.window_tape = lambda w, **k: tape
    run = arena.run_window(Window(symbol, start, end, (symbol,)), load_candidate("champion"))
    exposure = gross_exposure(run)
    idx = run.equity.loc[start:].index
    day = idx.normalize()
    close = tape[symbol]["close"]
    local = close.pct_change().reindex(idx).fillna(0.0)
    fx = dips.pounds_per(Path(data) / "dips", currency, close.index).reindex(idx, method="ffill")
    fx_ret = fx.pct_change().fillna(0.0)
    cash = dips.cf.uk_cash(day).to_numpy()
    held = exposure.loc[idx].shift(1).fillna(0.0).to_numpy()
    # Idle money stays in pounds at Bank Rate; only what is invested leaves it.
    engine = run.equity.loc[idx].pct_change().fillna(0.0).to_numpy() + held * (
        fx_ret.to_numpy() - cash)
    market = ((1 + local) * (1 + fx_ret) - 1).to_numpy() - cash
    return {"symbol": symbol, "start": str(day[0].date()), "end": str(day[-1].date()),
            "engine": engine, "market": market, "held": held, "cash": cash,
            "trades": sum(o.status in ("filled", "partial") for o in run.orders) // 2,
            "errors": len(run.errors)}


def yearly(total: np.ndarray) -> tuple[float, float]:
    growth = np.cumprod(1 + total)
    fall = float((growth / np.maximum.accumulate(np.maximum(growth, 1.0)) - 1).min())
    return float(growth[-1] ** (252 / len(total)) - 1), fall


def sharpe(x: np.ndarray) -> float:
    return float(x.mean() / x.std() * np.sqrt(252)) if x.std() > 0 else 0.0


def judge(r: dict, rng: np.random.Generator) -> dict:
    ret, fall = yearly(r["cash"] + r["engine"])
    low, high = 0.0, 1.0
    for _ in range(40):
        mid = (low + high) / 2
        low, high = (mid, high) if yearly(r["cash"] + mid * r["market"])[1] > fall else (low, mid)
    held, market = r["held"], r["market"]
    real = sharpe(held * market)
    shifts = rng.integers(20, len(held) - 20, TRIALS)
    beaten = float(np.mean([sharpe(np.roll(held, k) * market) < real for k in shifts]))
    return {"return": ret, "fall": fall, "cash": yearly(r["cash"])[0], "part": low,
            "hold": yearly(r["cash"] + low * market)[0], "sharpe": sharpe(r["engine"]),
            "market_sharpe": sharpe(market), "random": beaten, "invested": float(held.mean())}


@click.command()
@click.option("--data", type=click.Path(path_type=Path, exists=True), required=True)
@click.option("--jobs", default=4, show_default=True)
def main(data: Path, jobs: int) -> None:
    work = [(str(data), s, a, b) for s, (a, b) in CELLS]
    with ProcessPoolExecutor(jobs) as pool:
        results = list(pool.map(replay, work))
    rng = np.random.default_rng(1)
    print("| market | years | engine £/yr | worst fall | cash | part held for that fall | "
          "that part + cash | difference | Sharpe over cash (market) | beats random dates | "
          "invested | trades |")
    print("|---" * 12 + "|")
    for r in results:
        j = judge(r, rng)
        print(f"| {r['symbol']} | {r['start'][:4]}-{r['end'][:4]} | {j['return']:+.2%} | "
              f"{j['fall']:.1%} | {j['cash']:.2%} | {j['part']:.0%} | {j['hold']:+.2%} | "
              f"{j['return'] - j['hold']:+.2%} | {j['sharpe']:+.2f} ({j['market_sharpe']:+.2f}) | "
              f"{j['random']:.0%} | {j['invested']:.1%} | {r['trades']} |"
              + (f" {r['errors']} errors" if r["errors"] else ""))


if __name__ == "__main__":
    main()
