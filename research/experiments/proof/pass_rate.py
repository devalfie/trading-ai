"""
Can the real-money test be passed, and does it let an engine with no skill through?

    python research/experiments/proof/pass_rate.py replay     # AAPL,MSFT, tuning years only
    python research/experiments/proof/pass_rate.py history    # old years through the test
    python research/experiments/proof/pass_rate.py power      # made-up engines of known skill
    python research/experiments/proof/pass_rate.py looks      # the same, checked every month

Uses the test's own functions (``research/forward/report.py``). "before" is the test
as it was until 30 Dec 2026: no interest on the engine's idle cash, and in dollars
only the totals compared. No reserved year (2009-17, 2023 on) is read.
"""

from __future__ import annotations

import sys
from concurrent.futures import ProcessPoolExecutor
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "src")]

from trading_ai.research.forward import report  # noqa: E402
from trading_ai.research.forward.book import Account, Book  # noqa: E402

DATA = Path("/mnt/project-files/research/profit")
CACHE = Path("/tmp/proof")
SPANS = (("2001-03-13", "2008-12-31"), ("2020-02-03", "2022-12-30"))
YEAR = 252
US_RATE, UK_RATE, SHARE_PREMIUM = 0.036, 0.04, 0.05      # assumed for ``power`` and ``looks``
KEYS = ("cash", "mix", "dollars", "all")

# Bank Rate changes, as in the profit study (Bank of England).
BANK = """99-11-04 5.5,00-01-13 5.75,00-02-10 6,01-02-08 5.75,01-04-05 5.5,01-05-10 5.25,
01-08-02 5,01-09-18 4.75,01-10-04 4.5,01-11-08 4,03-02-06 3.75,03-07-10 3.5,03-11-06 3.75,
04-02-05 4,04-05-06 4.25,04-06-10 4.5,04-08-05 4.75,05-08-04 4.5,06-08-03 4.75,06-11-09 5,
07-01-11 5.25,07-05-10 5.5,07-07-05 5.75,07-12-06 5.5,08-02-07 5.25,08-04-10 5,08-10-08 4.5,
08-11-06 3,08-12-04 2,20-01-01 .75,20-03-11 .25,20-03-19 .1,21-12-16 .25,22-02-03 .5,
22-03-17 .75,22-05-05 1,22-06-16 1.25,22-08-04 1.75,22-09-22 2.25,22-11-03 3,22-12-15 3.5"""


# ── the test, before and after ───────────────────────────────

def _trading_only(book: Book) -> pd.Series:
    return pd.Series(dict(book.accounts[report.ENGINE].curve)).pct_change().dropna()


def judge(book: Book, records: list[Any], before: bool) -> dict[str, bool]:
    kept = report.with_interest
    if before:
        report.with_interest = _trading_only
    try:
        cash, mix = report.pound_yardsticks(records, book)
        usd = report.dollar_yardstick(book)
    finally:
        report.with_interest = kept
    assert usd is not None

    def clear(y: report.Yardstick) -> bool:
        return bool(y.gap_ci and y.gap_ci[0] > 0 and y.engine > y.other)

    out = {"cash": clear(cash), "mix": clear(mix),
           "dollars": usd.engine > usd.other if before else clear(usd)}
    # Interest counted, but dollars still compared by totals alone.
    loose = out["cash"] and out["mix"] and usd.engine > usd.other
    return {**out, "all": all(out.values()), "loose": loose}


def make_book(days: list[date], engine: np.ndarray, invested: np.ndarray, bills: np.ndarray,
              shares: np.ndarray) -> Book:
    """Daily returns from ``days[1]`` on; ``days[0]`` is the start."""
    def account(r: np.ndarray, held: np.ndarray) -> Account:
        level = np.concatenate([[1.0], np.cumprod(1 + r)])
        return Account(curve=list(zip(days, level.tolist(), strict=True)), invested=held.tolist())
    full = np.ones(len(bills))
    return Book({report.ENGINE: account(engine, invested), "tbill": account(bills, full),
                 "spy": account(shares, full)}, days)


def make_records(days: list[date], pound: np.ndarray, rate: np.ndarray) -> list[Any]:
    return [SimpleNamespace(asof=d, gbpusd=float(p), uk_rate=float(u))
            for d, p, u in zip(days, pound, rate, strict=True)]


# ── old years ────────────────────────────────────────────────

def _replay(span: tuple[str, str]) -> None:
    from loguru import logger

    from trading_ai.brokers.paper import CommissionModel
    from trading_ai.core.models import TimeFrame
    from trading_ai.research.arena.candidates import BUILTINS
    from trading_ai.research.arena.engine import engine_factory
    from trading_ai.sim import FixedSlippage, SimRunner

    logger.remove()
    start, end = (pd.Timestamp(x, tz="UTC") for x in span)
    names = ["AAPL", "MSFT"]
    full = {s: pd.read_pickle(DATA / "long" / f"{s}.pkl") for s in names}
    tape = {s: d[(d.index > start - pd.Timedelta(days=620)) & (d.index < end + pd.Timedelta(days=1))]
            for s, d in full.items()}
    index = sorted(set().union(*(d.index for d in tape.values())))
    res = SimRunner(engine_factory(names, BUILTINS["champion"].resolved_strategies()),
                    timeframe=TimeFrame.D1, initial_capital=100_000.0,
                    commission=CommissionModel(pct_fee=0.0005), slippage=FixedSlippage(bps=2),
                    fill_timing="next_open", warmup_bars=sum(t < start for t in index),
                    max_history=400).run(tape)
    equity = res.equity.astype(float)
    equity.index = pd.DatetimeIndex(equity.index)
    held = pd.DataFrame(0.0, index=equity.index, columns=names)
    for o in res.orders:
        if o.status in ("filled", "partial") and o.quantity > 0:
            held.loc[held.index >= pd.Timestamp(o.time), o.symbol] += \
                o.quantity if o.side == "buy" else -o.quantity
    value = sum(held[s].abs() * tape[s]["close"].reindex(equity.index).ffill() for s in names)
    out = pd.DataFrame({"equity": equity, "invested": value / equity})
    out.index = out.index.normalize()
    filled = sum(o.status in ("filled", "partial") for o in res.orders)
    years = (equity.index[-1] - equity.index[0]).days / 365.25
    out.to_pickle(CACHE / f"{span[0][:4]}.pkl")
    print(f"{span[0]} to {span[1]}: {(equity.iloc[-1] / equity.iloc[0]) ** (1 / years) - 1:+.2%} a "
          f"year, {out.invested.mean():.1%} invested, {filled / years:.1f} orders a year, "
          f"{len(res.errors)} errors", flush=True)


def load(span: tuple[str, str]) -> pd.DataFrame:
    """Daily: engine equity and share invested, T-bill and SPY returns, dollars per pound, Bank Rate."""
    df = pd.read_pickle(CACHE / f"{span[0][:4]}.pkl")
    gap = pd.Series(df.index, index=df.index).diff().dt.days.fillna(0)
    bills = pd.read_pickle(DATA / "long" / "IRX.pkl")["close"].reindex(df.index).ffill().bfill()
    df["bills"] = (bills.shift().bfill() / 100 * gap / 365).to_numpy()
    df["spy"] = pd.read_pickle(DATA / "long" / "SPY.pkl")["close"].reindex(df.index).ffill() \
        .pct_change().fillna(0.0)
    fx = pd.read_csv(DATA / "ecb_fx.csv", usecols=["Date", "USD", "GBP"], index_col="Date")
    fx.index = pd.to_datetime(fx.index, utc=True)
    fx = fx.sort_index()
    df["pound"] = (fx.USD.astype(float) / fx.GBP.astype(float)).reindex(df.index, method="ffill")
    bank = pd.Series({pd.Timestamp("20" + d if d[0] != "9" else "19" + d, tz="UTC"): float(r) / 100
                      for d, r in (x.split() for x in BANK.replace("\n", "").split(","))})
    df["bank"] = bank.reindex(df.index, method="ffill")
    assert not df.isna().any().any()
    return df


def _slice(df: pd.DataFrame) -> tuple[Book, list[Any]]:
    days = [t.date() for t in df.index]
    book = make_book(days, df.equity.pct_change().to_numpy()[1:], df.invested.to_numpy()[1:],
                     df.bills.to_numpy()[1:], df.spy.to_numpy()[1:])
    return book, make_records(days, df.pound.to_numpy(), df.bank.to_numpy())


def history() -> None:
    for span in SPANS:
        df = load(span)
        book, records = _slice(df)
        years = len(df) / YEAR
        idle = report.idle_cash(book)
        assert idle is not None
        print(f"\n{span[0]} to {span[1]}: a year, trading {(1 + idle.trading) ** (1 / years) - 1:+.2%}, "
              f"with interest {(1 + idle.together) ** (1 / years) - 1:+.2%}, "
              f"T-bills {(1 + idle.tbills) ** (1 / years) - 1:+.2%}")
        usd = report.dollar_yardstick(book)
        for y in [*report.pound_yardsticks(records, book), usd]:
            assert y is not None and y.gap_ci is not None
            print(f"  whole period, {y.label}: engine {y.engine:+.1%}, other {y.other:+.1%}, gap a "
                  f"year {y.gap_ci[0]:+.1%} to {y.gap_ci[1]:+.1%}")
        for length in (1, 2, 5):
            n = length * YEAR + 1
            starts = range(0, len(df) - n + 1, 21)
            if not starts:
                continue
            for before in (True, False):
                got = [judge(*_slice(df.iloc[i:i + n]), before) for i in starts]
                print(f"  {length} years, {len(got)} start months, {'before' if before else 'after '}: "
                      + ", ".join(f"{k} {sum(g[k] for g in got)}" for k in KEYS), flush=True)


# ── made-up engines ──────────────────────────────────────────

def _pool() -> list[np.ndarray]:
    """Per span, by day: engine return over cash, share invested, SPY over cash, pound move."""
    out = []
    for span in SPANS:
        d = load(span)
        out.append(np.column_stack([
            d.equity.pct_change().fillna(0.0) - d.invested.shift().fillna(0.0) * d.bills,
            d.invested, d.spy - d.bills, d.pound.pct_change().fillna(0.0)])[1:])
    return out


def draw(pool: list[np.ndarray], n: int, rng: np.random.Generator, sharpe: float, size: float,
         currency: bool) -> tuple[Book, list[Any]]:
    """``n`` days in 20-day blocks of real ones, the engine's average set for a given Sharpe."""
    everything = np.concatenate(pool)
    sd = everything[:, 0].std()
    parts, have = [], 0
    weights = np.array([len(p) for p in pool]) / len(everything)
    while have < n:
        p = pool[rng.choice(len(pool), p=weights)]
        i = int(rng.integers(0, len(p) - 20))
        parts.append(p[i:i + 20])
        have += 20
    x = np.concatenate(parts)[:n]
    skill = (x[:, 0] - everything[:, 0].mean() + sharpe * sd / np.sqrt(YEAR)) * size
    held = np.minimum(x[:, 1] * size, 1.0)
    bill = np.full(n, US_RATE / YEAR)
    shares = x[:, 2] - everything[:, 2].mean() + SHARE_PREMIUM / YEAR + bill
    move = x[:, 3] - everything[:, 3].mean() if currency else np.zeros(n)
    days = [t.date() for t in pd.bdate_range("2027-01-04", periods=n + 1)]
    book = make_book(days, skill + held * bill, held, bill, shares)
    pound = 1.3 * np.concatenate([[1.0], np.cumprod(1 + move)])
    return book, make_records(days, pound, np.full(n + 1, UK_RATE))


CASES = [(s, z, c) for s, z, c in (
    (0.0, 1.0, True), (0.44, 1.0, True), (1.0, 1.0, True), (2.0, 1.0, True),
    (0.0, 4.0, True), (0.44, 4.0, True), (1.0, 4.0, True), (2.0, 4.0, True),
    (0.44, 1.0, False), (1.0, 1.0, False), (2.0, 1.0, False))]


def _power(job: tuple[float, float, bool, int, int]) -> str:
    sharpe, size, currency, years, tries = job
    report.N_BOOT = 400
    pool, rng = _pool(), np.random.default_rng(int(sharpe * 100) + years)
    totals = {"before": 0, "after": 0, "loose": 0}
    each = dict.fromkeys(KEYS, 0)
    for _ in range(tries):
        made = draw(pool, years * YEAR, rng, sharpe, size, currency)
        old, new = judge(*made, True), judge(*made, False)
        totals["before"] += old["all"]
        totals["after"] += new["all"]
        totals["loose"] += new["loose"]
        for k in KEYS:
            each[k] += new[k]
    return (f"Sharpe {sharpe:<4} size x{size:.0f} {'pound moves' if currency else 'pound still'} "
            f"{years:>2} years: before {totals['before'] / tries:4.0%}, after {totals['after'] / tries:4.0%} "
            f"(cash {each['cash'] / tries:.0%}, mix {each['mix'] / tries:.0%}, dollars "
            f"{each['dollars'] / tries:.0%}); after without the stricter dollar check "
            f"{totals['loose'] / tries:4.0%}")


def _looks(job: tuple[float, int, int]) -> np.ndarray:
    """Per try: did it ever pass at a monthly check, before / after / after without
    the stricter dollar check, in five years."""
    size, seed, tries = job
    report.N_BOOT = 200
    pool, rng = _pool(), np.random.default_rng(seed)
    out = np.zeros((tries, 3), bool)
    for t in range(tries):
        book, records = draw(pool, 5 * YEAR, rng, 0.0, size, True)
        for n in range(YEAR, 5 * YEAR + 1, 21):
            cut = Book({k: Account(curve=a.curve[:n + 1], invested=a.invested[:n])
                        for k, a in book.accounts.items()}, book.days[:n + 1])
            new = judge(cut, records[:n + 1], False)
            out[t] |= (judge(cut, records[:n + 1], True)["all"], new["all"], new["loose"])
    return out


def main() -> None:
    CACHE.mkdir(exist_ok=True)
    what = sys.argv[1]
    if what == "history":
        history()
        return
    with ProcessPoolExecutor(4) as pool:
        if what == "replay":
            list(pool.map(_replay, SPANS))
        elif what == "power":
            for line in pool.map(_power, [(*c, y, 150) for c in CASES for y in (1, 3, 10)]):
                print(line, flush=True)
        elif what == "looks":
            for size in (1.0, 4.0):
                got = np.concatenate(list(pool.map(_looks, [(size, s, 50) for s in range(4)])))
                print(f"no skill, size x{size:.0f}, checked monthly for 5 years, ever passed: before "
                      f"{got[:, 0].mean():.1%}, after {got[:, 1].mean():.1%}, after without the "
                      f"stricter dollar check {got[:, 2].mean():.1%}", flush=True)


if __name__ == "__main__":
    main()
