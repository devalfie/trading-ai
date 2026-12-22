#!/usr/bin/env python
"""
What would the engine have done if it could only open names on the market-scan shortlist?

    python scripts/shortlist_study.py --cache /tmp/shortlist-cache   # repeat until it reports

Research only: nothing here connects the shortlist to the engine.

For every day of a TUNE window the scan's filters and ranking (``trading_ai.universe.scan``)
are applied to the S&P 500 members known that day (``research.data.universe``). The live
composite then trades the whole list, but may only *open* a name that is eligible that day;
a held name keeps being managed after it drops off. Costs are 5 + 2 bps with next-open
fills, as on the scoreboard. A loss stop ends trading, as live; the "resumed" rows show the
whole window for an owner who restarts it each time (that re-bases the 10% drawdown stop).
Signals don't depend on the account, so they are computed once
per stock and cached; computing stops after ``--budget`` seconds and a rerun carries on.

Only TUNE years are allowed (2005-2008 and 2019-2022). Stocks only, except the "+ ETFs"
row, which adds the corpus ETFs to the ranking as the live scan would.
"""

from __future__ import annotations

import pickle
import random
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import click
import numpy as np
import pandas as pd
from loguru import logger

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from backtest_report import stats  # noqa: E402
from idle_cash_study import compute_signals  # noqa: E402

from trading_ai.brokers.paper import CommissionModel  # noqa: E402
from trading_ai.core.models import RiskParameters, TimeFrame  # noqa: E402
from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig  # noqa: E402
from trading_ai.engine.exits import ExitConfig, ExitManager  # noqa: E402
from trading_ai.portfolio.overlay import PortfolioRiskOverlay  # noqa: E402
from trading_ai.research.data import load, universe  # noqa: E402
from trading_ai.risk.limits import TradingLimits  # noqa: E402
from trading_ai.sim import FixedSlippage, SimRunner  # noqa: E402
from trading_ai.sim.backtest import round_trips  # noqa: E402
from trading_ai.universe import scan  # noqa: E402

WINDOWS = {  # stock group, ETF group, first and last trading day (all TUNE)
    "2006-08": ("stocks_2005", "etf_2005", "2006-03-01", "2008-12-31"),
    "2020-22": ("stocks_2019", "etf_2019", "2020-02-03", "2022-12-30"),
}
CAPITAL = 100_000.0
LEAD = 400                      # bars before the window, as the benchmark gives the engine
TODAY = ("AAPL", "MSFT")
Allowed = dict[pd.Timestamp, list[str]]     # day → names that may be opened, best first


def rolling_metrics(bars: pd.DataFrame) -> pd.DataFrame:
    """``scan.metrics`` for every day at once (the columns ``scan.passes`` needs)."""
    close = bars["close"]
    return pd.DataFrame({
        "price": close,
        "dollar_volume": (close * bars["volume"]).rolling(scan.ADV_DAYS, min_periods=1).mean(),
        "history": np.arange(1, len(bars) + 1),
        "volatility": close.pct_change().rolling(scan.VOL_DAYS, min_periods=2).std()
        * np.sqrt(252),
    }, index=bars.index)


def passing_volume(bars: pd.DataFrame) -> dict[pd.Timestamp, float]:
    """Day → dollar volume, for the days this symbol passes the scan's filters."""
    m = rolling_metrics(bars)
    ok = [scan.passes(row, scan.Filters()) for row in m.to_dict("records")]
    return m.loc[ok, "dollar_volume"].to_dict()


def passing(volume: dict[str, dict], symbols: list[str], day: pd.Timestamp) -> dict[str, float]:
    return {s: volume[s][day] for s in symbols if day in volume.get(s, ())}


def lists(stock_group: str, etf_group: str, start: str, end: str,
          size: int) -> tuple[dict[str, Allowed], dict[str, pd.DataFrame]]:
    """Each variant's allowed names per day, and the bars they need."""
    cut = pd.Timestamp(end, tz="UTC")
    stocks = {s: f.loc[:cut] for s, f in load(stock_group).items()}
    etfs = {s: f.loc[:cut] for s, f in load(etf_group).items()}
    bars = {**stocks, **etfs}
    volume = {s: passing_volume(f) for s, f in bars.items() if len(f)}
    days = stocks[TODAY[0]].loc[pd.Timestamp(start, tz="UTC"):].index
    out: dict[str, Allowed] = {"AAPL, MSFT": {}, "shortlist": {}, "whole pool": {},
                               "shortlist + ETFs": {}}
    for day in days:
        # ``universe`` uses bars strictly before its date: ask for the morning after.
        members = universe(stock_group, (day + pd.Timedelta(days=1)).strftime("%Y-%m-%d")).symbols
        pool = passing(volume, list(members), day)
        ranked = sorted(pool, key=lambda s: (-pool[s], s))
        both = {**pool, **passing(volume, list(etfs), day)}
        out["AAPL, MSFT"][day] = list(TODAY)
        out["shortlist"][day] = ranked[:size]
        out["whole pool"][day] = ranked
        out["shortlist + ETFs"][day] = sorted(both, key=lambda s: (-both[s], s))[:size]
    return out, bars


def trimmed(bars: pd.DataFrame, start: str) -> tuple[pd.DataFrame, int]:
    """The window plus its lead-in, and the index of the first bar to signal on."""
    before = int((bars.index < pd.Timestamp(start, tz="UTC")).sum())
    drop = max(0, before - LEAD)
    return bars.iloc[drop:], max(scan.Filters().min_history - 1, before - drop)


def signals_for(symbol: str, bars: pd.DataFrame, start: str, path: Path) -> None:
    logger.remove()
    frame, first = trimmed(bars, start)
    result = compute_signals(symbol, frame, first) if first < len(frame) else {}
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(pickle.dumps(result))
    tmp.replace(path)


class _Gated:
    """The precomputed signal, shown only for names that may be opened or are held."""

    def __init__(self, symbol: str, signals: dict, allowed: dict, broker: Any) -> None:
        self.symbol, self.signals, self.allowed, self.broker = symbol, signals, allowed, broker

    def generate(self, df_primary: pd.DataFrame, **_: Any) -> Any:
        day = df_primary.index[-1]
        if self.symbol in self.allowed.get(day, ()) or self.broker.get_position(self.symbol):
            return self.signals.get(day)
        return None


def replay(tape: dict[str, pd.DataFrame], signals: dict[str, dict], allowed: Allowed,
           start: str, resume: bool = False) -> dict[str, Any]:
    by_day = {day: set(names) for day, names in allowed.items()}
    invested: list[float] = []
    held: list[int] = []
    engines: list[DecisionEngine] = []
    stops: list[pd.Timestamp] = []

    def factory(broker: Any, clock: Any) -> DecisionEngine:
        engine = DecisionEngine(
            broker, {s: _Gated(s, signals[s], by_day, broker) for s in tape},  # type: ignore[misc]
            config=EngineConfig(paper_mode=True, trading_enabled=True,
                                primary_timeframe=TimeFrame.D1),
            risk_params=RiskParameters(), initial_capital=CAPITAL,
            limits=TradingLimits.from_env(), exits=ExitManager(ExitConfig.from_env()),
            portfolio_overlay=PortfolioRiskOverlay.from_env(), clock=clock)
        check_risk = engine.check_risk

        def recorded() -> str | None:
            positions = broker.get_positions()
            invested.append(sum(abs(p.quantity * p.last_price) for p in positions)
                            / broker.get_account().equity)
            held.append(len(positions))
            if resume and engine.pause_reason:    # the owner presses resume the next day
                engine.resume()
            was = engine.pause_reason
            tripped = check_risk()
            if engine.pause_reason and not was:
                stops.append(pd.Timestamp(clock()))
            return tripped

        engine.check_risk = recorded        # type: ignore[method-assign]
        engines.append(engine)
        return engine

    days = sorted(set().union(*(f.index for f in tape.values())))
    warmup = sum(1 for d in days if d < pd.Timestamp(start, tz="UTC"))
    res = SimRunner(factory, timeframe=TimeFrame.D1, initial_capital=CAPITAL,
                    commission=CommissionModel(pct_fee=0.0005), slippage=FixedSlippage(bps=2.0),
                    fill_timing="next_open", warmup_bars=warmup, max_history=LEAD).run(tape)
    if res.errors:
        raise RuntimeError(f"{len(res.errors)} replay errors, first: {res.errors[0]}")
    equity = res.equity.astype(float)
    equity.index = pd.DatetimeIndex(equity.index)
    out = stats(equity, round_trips(res.orders), len(res.orders), CAPITAL)
    out.update(invested=float(np.mean(invested)), max_invested=float(np.max(invested)),
               positions=float(np.mean(held)),
               stopped=f"{stops[0]:%Y-%m-%d}" if stops else "", stops=len(stops))
    return out


def replay_job(cache: Path, size: int, window: str, run: tuple[str, int, str],
               path: Path) -> None:
    from trading_ai.risk import policy

    logger.remove()
    cfg, variants, bars = pickle.loads((cache / f"lists-{size}.pkl").read_bytes())[window]
    label, seed, mode = run
    allowed, start = variants[label], cfg[2]
    names = list(dict.fromkeys(s for day in allowed.values() for s in day))
    if seed:        # who is offered capital first when a cap binds
        names = random.Random(seed).sample(names, len(names))
    signals = {s: pickle.loads((cache / window / f"s-{s}.pkl").read_bytes()) for s in names}
    original = policy.sector_of
    if mode == "uncapped":
        policy.sector_of = lambda _s: None      # type: ignore[assignment]
    try:
        result = replay({s: trimmed(bars[s], start)[0] for s in names}, signals, allowed, start,
                        resume=mode == "resumed")
    finally:        # workers are reused: the next run must see the ceiling again
        policy.sector_of = original
    path.write_bytes(pickle.dumps(result))


def row(label: str, s: dict[str, Any]) -> str:
    return (f"| {label} | {s['total_return']:+.1%} | {s['cagr']:+.2%} | {s['sharpe']:.2f} | "
            f"{s['max_drawdown']:.1%} | {s['closed_trades']} | {s['invested']:.0%} | "
            f"{s['positions']:.1f} | {s['stopped'] or 'never'}"
            + (f" ({s['stops']} times)" if s["stops"] > 1 else "") + " |")


@click.command()
@click.option("--cache", type=click.Path(path_type=Path), required=True,
              help="Where computed signals are kept (never commit them)")
@click.option("--size", default=scan.Filters().size, show_default=True, help="Shortlist length")
@click.option("--jobs", default=4, show_default=True)
@click.option("--budget", default=540.0, show_default=True,
              help="Seconds of signal computing before stopping; rerun to continue")
@click.option("--shuffles", default=2, show_default=True,
              help="Extra random orders for the large lists (who gets capital first)")
@click.option("--no-sector-cap", is_flag=True,
              help="[limit] also replay the large lists without the sector ceiling")
def main(cache: Path, size: int, jobs: int, budget: float, shuffles: int,
         no_sector_cap: bool) -> None:
    logger.remove()
    started = time.monotonic()
    cache.mkdir(parents=True, exist_ok=True)
    saved = cache / f"lists-{size}.pkl"
    if saved.exists():
        data = pickle.loads(saved.read_bytes())
    else:
        data = {name: (cfg, *lists(*cfg, size)) for name, cfg in WINDOWS.items()}
        saved.write_bytes(pickle.dumps(data))
    todo = []
    for name, (cfg, variants, bars) in data.items():
        folder = cache / name
        folder.mkdir(parents=True, exist_ok=True)
        need = sorted({s for allowed in variants.values() for day in allowed.values() for s in day})
        todo += [(s, bars[s], cfg[2], folder / f"s-{s}.pkl") for s in need
                 if not (folder / f"s-{s}.pkl").exists()]
    if todo:
        click.echo(f"{len(todo)} stocks still need signals")
        with ProcessPoolExecutor(jobs) as pool:
            running = {pool.submit(signals_for, *t) for t in todo[:jobs * 2]}
            queue = todo[jobs * 2:]
            while running:
                done = next(as_completed(running))
                running.remove(done)
                done.result()
                if queue and time.monotonic() - started < budget:
                    running.add(pool.submit(signals_for, *queue.pop(0)))
        if queue:
            click.echo(f"Time budget used; {len(queue)} left. Run again.")
            return

    plan: dict[tuple[str, tuple[str, int, str]], Path] = {}
    for name, (_, variants, _bars) in data.items():
        for label in variants:
            runs = [(label, 0, "")]
            if label != "AAPL, MSFT":
                runs += [(label, seed, "") for seed in range(1, shuffles + 1)]
                runs.append((label, 0, "resumed"))
                if no_sector_cap:
                    runs.append((label, 0, "uncapped"))
            for run in runs:
                plan[name, run] = cache / name / f"r-{size}-{run[0]}-{run[1]}-{run[2] or 'live'}.pkl"
    waiting = [(cache, size, window, run, path) for (window, run), path in plan.items()
               if not path.exists()]
    if waiting:
        click.echo(f"{len(waiting)} replays to run")
        with ProcessPoolExecutor(jobs) as pool:
            running = {pool.submit(replay_job, *w) for w in waiting[:jobs]}
            pending = waiting[jobs:]
            while running:
                done = next(as_completed(running))
                running.remove(done)
                done.result()
                if pending and time.monotonic() - started < budget / 2:
                    running.add(pool.submit(replay_job, *pending.pop(0)))
        if pending:
            click.echo(f"Time budget used; {len(pending)} replays left. Run again.")
            return

    for name, (cfg, variants, bars) in data.items():
        start = cfg[2]
        click.echo(f"\n## {name} ({start} to {cfg[3]})\n")
        sizes = {k: np.mean([len(v) for v in a.values()]) for k, a in variants.items()}
        click.echo("Names eligible per day: "
                   + ", ".join(f"{k} {n:.0f}" for k, n in sizes.items()) + "\n")
        click.echo("| run | return | CAGR | Sharpe | max DD | trades | invested | positions | first loss stop |")
        click.echo("|---|---:|---:|---:|---:|---:|---:|---:|---|")
        for (window, (label, seed, mode)), path in plan.items():
            if window == name:
                text = label + (f", random order {seed}" if seed else "")
                text += {"": "", "uncapped": " [limit] no sector cap",
                         "resumed": " [limit] resumed after each stop"}[mode]
                click.echo(row(text, pickle.loads(path.read_bytes())))
        spy = bars["SPY"]["close"].loc[pd.Timestamp(start, tz="UTC"):]
        dd = float((spy / spy.cummax() - 1).min())
        daily = spy.pct_change().dropna()
        click.echo(f"\nSPY bought and held: {spy.iloc[-1] / spy.iloc[0] - 1:+.1%}, Sharpe "
                   f"{daily.mean() / daily.std() * np.sqrt(252):.2f}, max DD {dd:.1%}")


if __name__ == "__main__":
    main()
