#!/usr/bin/env python
"""
H7: does buying the strongest S&P 500 stocks beat what the engine does now?

    python research/experiments/xsmom/study.py tune               # every variant, tuning years
    python research/experiments/xsmom/study.py control NAME       # same setup, random picks
    python research/experiments/xsmom/study.py holdout NAME --i-logged-it

Runs ``strategies/xsmom.py`` through the live engine (SimRunner, default risk
limits, next-open fills, 5 + 2 bps) on point-in-time index members. Prices after
the chosen window are cut off before anything is computed. ``holdout`` is one run
for one final candidate; write the line in bench/holdout-log.md first.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Any

import click
import numpy as np
import pandas as pd
from loguru import logger

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))

from trading_ai.backtesting.research import deflated_sharpe_ratio, sharpe_ratio  # noqa: E402
from trading_ai.brokers.paper import CommissionModel  # noqa: E402
from trading_ai.core.models import RiskParameters, TimeFrame  # noqa: E402
from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig  # noqa: E402
from trading_ai.research.data import load, universe  # noqa: E402
from trading_ai.sim import FixedSlippage, SimRunner  # noqa: E402
from trading_ai.sim.backtest import round_trips  # noqa: E402
from trading_ai.strategies.base import StrategyMode  # noqa: E402
from trading_ai.strategies.registry import StrategySpec  # noqa: E402
from trading_ai.strategies.router import StrategyRouter  # noqa: E402
from trading_ai.strategies.xsmom import MomentumSelector, XSMOMParams, XSMOMStrategy  # noqa: E402

CAPITAL = 100_000.0
HISTORY = 60                 # bars the engine sees; the selector has its own history


@dataclass(frozen=True)
class Window:
    name: str
    stocks: str
    etfs: str
    start: str               # first possible trading day (needs a year of history before)
    end: str


TUNE = (Window("2006-08", "stocks_2005", "etf_2005", "2006-02-01", "2008-12-31"),
        Window("2020-22", "stocks_2019", "etf_2019", "2020-02-01", "2022-12-31"))
HOLDOUT = (Window("2009-12", "stocks_2005", "etf_2005", "2009-01-01", "2012-09-12"),
           Window("2013-17", "stocks_2012", "etf_2005", "2013-03-01", "2017-11-10"))

BASE = XSMOMParams()
VARIANTS: dict[str, XSMOMParams] = {
    "base 12-1, top 15, market filter": BASE,
    "6-1": replace(BASE, lookback=126),
    "9-1": replace(BASE, lookback=189),
    "12-0": replace(BASE, skip=0),
    "risk-adjusted": replace(BASE, risk_adjusted=True),
    "top 5": replace(BASE, top_n=5, keep_n=10),
    "top 10": replace(BASE, top_n=10, keep_n=20),
    "no buffer": replace(BASE, keep_n=15),
    "wide buffer": replace(BASE, keep_n=60),
    "no market filter": replace(BASE, market_sma=0),
    "100-day filter": replace(BASE, market_sma=100),
    "daily filter": replace(BASE, daily_filter=True),
    "top 5, daily filter": replace(BASE, top_n=5, keep_n=10, daily_filter=True),
    "calm half": replace(BASE, calm_half=True),
    "calm half, top 5": replace(BASE, calm_half=True, top_n=5, keep_n=10),
    "calm half, top 5, daily filter": replace(BASE, calm_half=True, top_n=5, keep_n=10,
                                              daily_filter=True),
    "stop 2 ATR": replace(BASE, stop_atr=2.0),
    "stop 8 ATR": replace(BASE, stop_atr=8.0),
}


@dataclass(frozen=True)
class Data:
    bars: dict[str, pd.DataFrame]
    closes: pd.DataFrame
    market: pd.Series


@lru_cache(maxsize=4)
def data(w: Window) -> Data:
    bars = {s: df.loc[:w.end] for s, df in load(w.stocks).items()}
    bars = {s: df for s, df in bars.items() if len(df)}
    market = load(w.etfs, ["SPY"])["SPY"].loc[:w.end, "close"]
    return Data(bars, pd.DataFrame({s: df["close"] for s, df in bars.items()}), market)


MEMBERS: dict[tuple[str, pd.Timestamp], tuple[str, ...]] = {}


def members(group: str, day: pd.Timestamp) -> tuple[str, ...]:
    if (group, day) not in MEMBERS:
        MEMBERS[group, day] = universe(group, f"{day:%Y-%m-%d}").symbols
    return MEMBERS[group, day]


def random_score(seed: int, ranking: MomentumSelector) -> Callable[[pd.DataFrame], pd.Series]:
    """Random order of the stocks ``ranking`` could rank, redrawn twice a year."""
    def score(past: pd.DataFrame) -> pd.Series:
        past = past[ranking.momentum(past).dropna().index]
        day = past.index[-1]
        rng = np.random.default_rng([seed, day.year, (day.month - 1) // 6])
        draw = pd.Series(rng.random(5000))
        # Stable per symbol: the draw must not depend on who else is a member.
        slot = [int.from_bytes(s.encode(), "big") % 4999 for s in past.columns]
        return pd.Series(draw.iloc[slot].to_numpy(), index=past.columns)
    return score


def with_payout(df: pd.DataFrame, days: pd.DatetimeIndex, extra: int = 5) -> pd.DataFrame:
    """A stock that stops trading gets a few flat bars so a holder can cash out."""
    after = days[days > df.index[-1]][:extra]
    if not len(after):
        return df
    last = float(df["close"].iloc[-1])
    flat = pd.DataFrame({c: last for c in ("open", "high", "low", "close")}, index=after)
    return pd.concat([df, flat.assign(volume=0.0)])


class _PayoutAware(MomentumSelector):
    """Drops a stock from the list as soon as its real prices have ended."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._by_day: dict[pd.Timestamp, dict[str, int]] = {}

    def targets(self, day: pd.Timestamp) -> dict[str, int]:
        if day not in self._by_day:
            now = self._closes.loc[day]
            self._by_day[day] = {s: r for s, r in super().targets(day).items()
                                 if pd.notna(now[s])}
        return self._by_day[day]


def run(w: Window, cfg: XSMOMParams, seed: int | None = None) -> dict[str, Any]:
    logger.remove()
    d = data(w)
    score = None if seed is None else random_score(seed, MomentumSelector(
        replace(cfg, market_sma=0), d.closes, lambda _day: ()))
    selector = _PayoutAware(cfg, d.closes, lambda day: members(w.stocks, day),
                            market=d.market, score=score)
    start = pd.Timestamp(w.start, tz="UTC")
    days = d.closes.index
    # Only stocks that are ever listed can trade, so only they need replaying.
    # A stock's tape starts HISTORY bars before it is first listed; it cannot trade earlier.
    picks: dict[str, pd.Timestamp] = {}
    for i in range(int(days.searchsorted(start)), len(days)):
        for sym in selector.targets(days[i]):
            picks.setdefault(sym, days[max(0, i - HISTORY)])
    if not picks:
        raise RuntimeError(f"{w.name}: nothing was ever picked")
    tape = {s: with_payout(d.bars[s], days).loc[picks[s]:] for s in sorted(picks)}
    index = sorted(set().union(*(df.index for df in tape.values())))
    invested: list[float] = []
    engines: list[DecisionEngine] = []
    paused_on: list[Any] = []

    def factory(broker: Any, clock: Any) -> DecisionEngine:
        def positions() -> dict[str, Any]:
            return {p.symbol: p for p in broker.get_positions()}

        gens = {s: StrategyRouter(s, [(StrategySpec("xsmom", "xsmom", mode=StrategyMode.PAPER),
                                       XSMOMStrategy(selector))], positions=positions)
                for s in tape}
        engine = DecisionEngine(broker, gens,  # type: ignore[arg-type]
                                config=EngineConfig(primary_timeframe=TimeFrame.D1),
                                risk_params=RiskParameters(), initial_capital=CAPITAL,
                                clock=clock)
        check_risk = engine.check_risk

        def recorded() -> str | None:
            gross = sum(abs(p.quantity * p.last_price) for p in broker.get_positions())
            invested.append(gross / broker.get_account().equity)
            reason = check_risk()
            if engines[0].is_paused and not paused_on:
                paused_on.append(clock())
            return reason

        engine.check_risk = recorded  # type: ignore[method-assign]
        engines.append(engine)
        return engine

    res = SimRunner(factory, timeframe=TimeFrame.D1, initial_capital=CAPITAL,
                    commission=CommissionModel(pct_fee=5 / 10_000),
                    slippage=FixedSlippage(bps=2.0), fill_timing="next_open",
                    warmup_bars=sum(1 for t in index if t < start),
                    max_history=HISTORY).run(tape)
    if res.errors:
        raise RuntimeError(f"{len(res.errors)} replay errors, first: {res.errors[0]}")
    eq = res.equity.astype(float)
    eq.index = pd.DatetimeIndex(eq.index)
    trades = round_trips(res.orders)
    return {"equity": eq, "invested": float(np.mean(invested)), "trades": len(trades),
            "paused": engines[0].pause_reason, "paused_on": paused_on[0] if paused_on else None}


def describe(r: dict[str, Any]) -> dict[str, Any]:
    eq = r["equity"]
    years = (eq.index[-1] - eq.index[0]).days / 365.25
    return {"return": eq.iloc[-1] / CAPITAL - 1, "cagr": (eq.iloc[-1] / CAPITAL) ** (1 / years) - 1,
            "sharpe": sharpe_ratio(eq.pct_change().dropna()),
            "max_dd": float((eq / eq.cummax() - 1).min()), "trades": r["trades"],
            "invested": r["invested"], "paused": r["paused_on"]}


def job(args: tuple[Window, XSMOMParams, int | None]) -> dict[str, Any]:
    return run(*args)


def warm(ws: tuple[Window, ...]) -> None:
    """Load prices and month-start member lists once; forked workers inherit them."""
    for w in ws:
        days = data(w).closes.index
        firsts = [b for a, b in zip(days[:-1], days[1:], strict=True) if a.month != b.month]
        with ProcessPoolExecutor(4) as pool:
            found = pool.map(universe, [w.stocks] * len(firsts), [f"{d:%Y-%m-%d}" for d in firsts])
            MEMBERS.update({(w.stocks, d): u.symbols
                            for d, u in zip(firsts, found, strict=True)})


def show(name: str, runs: list[dict[str, Any]], ws: tuple[Window, ...]) -> float:
    rets = pd.concat([r["equity"].pct_change().dropna() for r in runs])
    pooled = sharpe_ratio(rets)
    cells = []
    for w, r in zip(ws, runs, strict=True):
        s = describe(r)
        halt = f" STOPPED {s['paused']:%Y-%m}" if s["paused"] else ""
        cells.append(f"{w.name}: {s['return']:+6.1%} Sh {s['sharpe']:5.2f} DD {s['max_dd']:6.1%} "
                     f"n {s['trades']:3d} inv {s['invested']:3.0%}{halt}")
    click.echo(f"{name:34s} pooled {pooled:5.2f} | " + " | ".join(cells))
    return pooled


def market_row(ws: tuple[Window, ...]) -> None:
    for w in ws:
        d = data(w)
        spy = d.market.loc[w.start:]
        r = spy.pct_change().dropna()
        click.echo(f"SPY buy and hold {w.name}: {spy.iloc[-1] / spy.iloc[0] - 1:+.1%} "
                   f"Sharpe {sharpe_ratio(r):.2f} max DD {(spy / spy.cummax() - 1).min():.1%}")


@click.group()
def cli() -> None:
    pass


@cli.command()
def signal() -> None:
    """
    The ranking alone, tuning years: next-month return of the picks less the
    average member's. No costs, stops or limits, so an upper bound on what the
    ranking offers.
    """
    warm(TUNE)
    rows = {"12-1": BASE, "6-1": VARIANTS["6-1"], "12-1 risk-adjusted": VARIANTS["risk-adjusted"],
            "12-1 calm half": VARIANTS["calm half"]}
    for name, cfg in rows.items():
        spread: dict[str, list[float]] = {"top 15": [], "top 10%": [], "bottom 10%": []}
        by_window = []
        for w in TUNE:
            d = data(w)
            days = d.closes.index
            filled = d.closes.ffill()
            sel = MomentumSelector(replace(cfg, market_sma=0), d.closes, lambda _d: ())
            first = int(days.searchsorted(pd.Timestamp(w.start, tz="UTC")))
            marks = [i for i in sel._rebalances if i >= first] + [len(days) - 2]
            for a, b in zip(marks[:-1], marks[1:], strict=True):
                who = [s for s in members(w.stocks, days[a]) if pd.notna(d.closes[s].iloc[a])]
                score = sel.momentum(d.closes.iloc[:a + 1][who]).dropna().sort_values()
                nxt = filled[who].iloc[b + 1] / filled[who].iloc[a + 1] - 1
                tenth = len(score) // 10
                for key, pick in (("top 15", score.index[-15:]), ("top 10%", score.index[-tenth:]),
                                  ("bottom 10%", score.index[:tenth])):
                    spread[key].append(float(nxt[pick].mean() - nxt.mean()))
            by_window.append(np.mean(spread["top 10%"][-(len(marks) - 1):]))
        cells = []
        for key, x in spread.items():
            t = np.mean(x) / np.std(x, ddof=1) * np.sqrt(len(x))
            cells.append(f"{key} {np.mean(x):+.2%}/month (t {t:+.1f})")
        click.echo(f"{name:20s} n {len(spread['top 15'])} | " + " | ".join(cells) + " | top 10% by window "
                   + ", ".join(f"{v:+.2%}" for v in by_window))


@cli.command()
@click.option("--only", default="", help="Variants to run, separated by ; (default: all)")
@click.option("--jobs", default=4, show_default=True)
def tune(only: str, jobs: int) -> None:
    """Every variant on the tuning years."""
    names = [n for n in VARIANTS if not only or n in only.split(";")]
    warm(TUNE)
    todo = [(w, VARIANTS[n], None) for n in names for w in TUNE]
    with ProcessPoolExecutor(jobs) as pool:
        out = list(pool.map(job, todo))
    pooled = [show(name, out[2 * i:2 * i + 2], TUNE) for i, name in enumerate(names)]
    if only:
        return
    best = int(np.argmax(pooled))
    rets = pd.concat([r["equity"].pct_change().dropna() for r in out[2 * best:2 * best + 2]])
    # deflated_sharpe_ratio takes the spread of per-year Sharpes across the trials.
    dsr = deflated_sharpe_ratio(rets, n_trials=len(pooled),
                                trial_sharpes_std=float(np.std(pooled, ddof=1)))
    click.echo(f"best: {names[best]}; deflated Sharpe {dsr:.2f} for {len(pooled)} trials")
    market_row(TUNE)


@cli.command()
@click.argument("name", type=click.Choice(list(VARIANTS)))
@click.option("--seeds", default=20, show_default=True)
@click.option("--jobs", default=4, show_default=True)
def control(name: str, seeds: int, jobs: int) -> None:
    """The same setup with random picks: is the ranking worth anything?"""
    warm(TUNE)
    todo = [(w, VARIANTS[name], s) for s in range(seeds) for w in TUNE]
    with ProcessPoolExecutor(jobs) as pool:
        out = list(pool.map(job, todo))
        real = list(pool.map(job, [(w, VARIANTS[name], None) for w in TUNE]))
    score = show(name, real, TUNE)
    pooled = [show(f"random {s}", out[2 * s:2 * s + 2], TUNE) for s in range(seeds)]
    click.echo(f"random picks: median {np.median(pooled):.2f}, 5-95% {np.quantile(pooled, .05):.2f} "
               f"to {np.quantile(pooled, .95):.2f}; the ranking beats {np.mean(score > np.array(pooled)):.0%}")


@cli.command()
@click.argument("name", type=click.Choice(list(VARIANTS)))
@click.option("--i-logged-it", is_flag=True, required=True)
def holdout(name: str, i_logged_it: bool) -> None:
    """One run of the final candidate on the held-out years."""
    if not i_logged_it:
        raise click.ClickException("write the line in bench/holdout-log.md first")
    warm(HOLDOUT)
    with ProcessPoolExecutor(2) as pool:
        out = list(pool.map(job, [(w, VARIANTS[name], None) for w in HOLDOUT]))
    show(name, out, HOLDOUT)
    market_row(HOLDOUT)


if __name__ == "__main__":
    cli()
