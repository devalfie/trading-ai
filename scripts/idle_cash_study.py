#!/usr/bin/env python
"""
Where does the cash sit idle, and what would put it to work?

    python scripts/idle_cash_study.py --csv prices.csv --symbols AAPL,MSFT,IBM,GOOG \
        --start 2001-03-01 --end 2008-12-31 --tbill tbill.csv

Replays daily bars through the live engine and prints, per variant, the return, Sharpe,
drawdown, the average share of the account invested, and why each stock-day ended without
an order. Variants marked ``[limit]`` loosen a risk limit. They exist only as evidence for
the owner; nothing here changes what the engine does.

``--closes`` adds stocks from a wide close-only table (Date, SYM1, SYM2, ...). Their daily
range is widened from close-to-close moves and orders fill at the NEXT close, which is later
than the live engine would fill.

``--tbill`` (Date, yield as a fraction, e.g. 0.05) also replays each variant with the
paper T-bill sweep (``portfolio/cash_sweep.py``), on fund prices built from that yield.

Signals don't depend on the account, so each stock's are computed once (in parallel) and
reused by every variant. One approximation follows: live, the 3-day cooldown skips a few
signal calculations that feed the adaptive source weights.
"""

from __future__ import annotations

import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import click
import numpy as np
import pandas as pd
from loguru import logger

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).parent))

from backtest_report import load_csv, stats  # noqa: E402

from trading_ai.brokers.paper import CommissionModel  # noqa: E402
from trading_ai.core.models import RiskParameters, Signal, TimeFrame  # noqa: E402
from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig  # noqa: E402
from trading_ai.portfolio.cash_sweep import CashSweep  # noqa: E402
from trading_ai.research.tournament import LIVE_THRESHOLD  # noqa: E402
from trading_ai.sim import FixedSlippage, SimRunner  # noqa: E402
from trading_ai.sim.backtest import round_trips  # noqa: E402
from trading_ai.strategies.adapter import StrategySignalAdapter  # noqa: E402
from trading_ai.strategies.registry import StrategySpec, default_registry  # noqa: E402

HISTORY = 400          # bars the engine sees, as in backtest_report.py
RANGE_WIDENING = 0.43  # real daily range vs close-to-close, AAPL/MSFT/IBM 2000-2008

Signals = dict[pd.Timestamp, Signal | None]


@dataclass(frozen=True)
class Variant:
    name: str
    risk: RiskParameters | None = None
    engine: EngineConfig | None = None


def variants() -> list[Variant]:
    risk = RiskParameters()
    return [
        Variant("live settings"),
        Variant("new shorts allowed", engine=EngineConfig(primary_timeframe=TimeFrame.D1,
                                                          allow_short=True)),
        Variant("add to positions", engine=EngineConfig(primary_timeframe=TimeFrame.D1,
                                                        add_to_positions=True)),
        *(Variant(f"[limit] confidence floor {f:.2f}", risk=replace(risk, min_confidence=f))
          for f in (0.45, 0.35, 0.20, 0.0)),
        Variant("[limit] 10% per trade", risk=replace(risk, max_position_size_pct=0.10)),
        Variant("[limit] 7.5% per trade", risk=replace(risk, max_position_size_pct=0.075)),
    ]


def bars_from_closes(close: pd.Series) -> pd.DataFrame:
    """OHLCV stand-in when only closes exist (``open`` = close, so fills are a day late)."""
    prev = close.shift().fillna(close)
    move = (close - prev).abs()
    pad = RANGE_WIDENING * move.rolling(20, min_periods=1).mean()
    return pd.DataFrame({
        "open": close,
        "high": np.maximum(close, prev) + pad,
        "low": (np.minimum(close, prev) - pad).clip(lower=close * 0.5),
        "close": close, "volume": 1e6,
    })


def compute_signals(symbol: str, bars: pd.DataFrame, warmup: int) -> Signals:
    """The live composite's signal on every bar, using only bars up to that one."""
    logger.remove()
    spec = StrategySpec(id="composite", kind="composite",
                        params={"min_composite_score": LIVE_THRESHOLD})
    gen = StrategySignalAdapter(default_registry().build(spec, symbol), symbol)
    return {bars.index[i]: gen.generate(df_primary=bars.iloc[max(0, i + 1 - HISTORY):i + 1])
            for i in range(warmup, len(bars))}


class _Precomputed:
    def __init__(self, signals: Signals) -> None:
        self._signals = signals

    def generate(self, df_primary: pd.DataFrame, **_: Any) -> Signal | None:
        return self._signals.get(df_primary.index[-1])


def replay(tape: dict[str, pd.DataFrame], signals: dict[str, Signals], variant: Variant, *,
           capital: float = 100_000.0, commission_bps: float = 5.0,
           slippage_bps: float = 2.0, fund: pd.Series | None = None) -> dict[str, Any]:
    """One variant through the live engine: stats, share invested per day, skip reasons."""
    reasons: Counter[str] = Counter()
    invested: list[float] = []
    engines: list[DecisionEngine] = []

    def factory(broker: Any, clock: Any) -> DecisionEngine:
        sweep = (None if fund is None
                 else CashSweep(broker, lambda: fund.loc[:clock()]))
        engine = DecisionEngine(
            broker, {s: _Precomputed(signals[s]) for s in tape},  # type: ignore[misc]
            config=variant.engine or EngineConfig(primary_timeframe=TimeFrame.D1),
            risk_params=variant.risk, initial_capital=capital, clock=clock)
        decide, check_risk = engine.decide, engine.check_risk

        def counted_decide(*args: Any, **kwargs: Any) -> Any:
            d = decide(*args, **kwargs)
            reason = d.skipped or "order"
            reasons["confidence floor" if reason.startswith("risk: Confidence") else reason] += 1
            return d

        def recorded_check() -> str | None:
            gross = sum(abs(p.quantity * p.last_price) for p in broker.get_positions())
            invested.append(gross / broker.get_account().equity)
            if sweep is not None:
                sweep.accrue()
            return check_risk()

        engine.decide = counted_decide          # type: ignore[method-assign]
        engine.check_risk = recorded_check      # type: ignore[method-assign]
        engines.append(engine)
        return engine

    res = SimRunner(factory, timeframe=TimeFrame.D1, initial_capital=capital,
                    commission=CommissionModel(pct_fee=commission_bps / 10_000),
                    slippage=FixedSlippage(bps=slippage_bps), fill_timing="next_open",
                    warmup_bars=0, max_history=60).run(tape)
    if res.errors:
        raise RuntimeError(f"{len(res.errors)} replay errors, first: {res.errors[0]}")
    equity = res.equity.astype(float)
    equity.index = pd.DatetimeIndex(equity.index)
    return {"stats": stats(equity, round_trips(res.orders), len(res.orders), capital),
            "equity": equity, "invested": np.array(invested), "reasons": reasons,
            "paused": engines[0].pause_reason}


def fund_index(tbill: pd.Series, fee: float = 0.0015) -> pd.Series:
    """
    Stand-in total-return closes for a T-bill ETF, built from the 3-month yield
    less the fund fee. A day's growth uses the yield published the day before.
    """
    days = pd.Series(tbill.index, index=tbill.index).diff().dt.days.fillna(0.0)
    rate = (tbill.shift().fillna(0.0) - fee).clip(lower=0.0)
    return (1 + rate * days / 365).cumprod() * 100.0


def _load_tbill(path: Path) -> pd.Series:
    raw = pd.read_csv(path)
    index = pd.DatetimeIndex(pd.to_datetime(raw.iloc[:, 0], utc=True))
    return pd.Series(raw.iloc[:, 1].to_numpy(float), index=index).dropna().sort_index()


@click.command()
@click.option("--csv", "csv_path", type=click.Path(exists=True, path_type=Path), required=True)
@click.option("--symbols", default="AAPL,MSFT,IBM,GOOG", show_default=True)
@click.option("--closes", type=click.Path(exists=True, path_type=Path), default=None,
              help="Extra stocks: wide table of adjusted closes")
@click.option("--start", required=True, help="First trading day (YYYY-MM-DD)")
@click.option("--end", required=True, help="Last trading day")
@click.option("--tbill", type=click.Path(exists=True, path_type=Path), default=None)
@click.option("--fund-fee", default=0.0015, show_default=True, help="T-bill fund fee per year")
@click.option("--warmup", default=259, show_default=True)
@click.option("--jobs", default=4, show_default=True)
def main(csv_path: Path, symbols: str, closes: Path | None, start: str, end: str,
         tbill: Path | None, fund_fee: float, warmup: int, jobs: int) -> None:
    logger.remove()
    t0, t1 = pd.Timestamp(start, tz="UTC"), pd.Timestamp(end, tz="UTC")
    tape = load_csv(csv_path, [s.strip().upper() for s in symbols.split(",") if s.strip()])
    if closes is not None:
        table = pd.read_csv(closes, index_col=0, parse_dates=True)
        table.index = pd.DatetimeIndex(table.index, tz="UTC", name="timestamp")
        for sym in table.columns.difference(list(tape)):
            tape[sym] = bars_from_closes(table[sym].dropna())
    # Enough bars before `start` for the indicators, none after `end`.
    lead = pd.Timedelta(days=int((warmup + HISTORY) * 1.6))
    tape = {s: df.loc[t0 - lead:t1] for s, df in tape.items()}
    tape = {s: df for s, df in tape.items() if len(df) > warmup + 100}
    if not tape:
        raise click.ClickException("no symbol has enough bars")

    with ProcessPoolExecutor(jobs) as pool:
        done = {s: pool.submit(compute_signals, s, df, warmup) for s, df in tape.items()}
        signals = {s: f.result() for s, f in done.items()}
    window = {s: df.loc[t0:] for s, df in tape.items()}
    rates = _load_tbill(tbill) if tbill else None

    click.echo(f"{len(tape)} stocks, {start} to {end}")
    for v in variants():
        r = replay(window, signals, v)
        s, inv = r["stats"], r["invested"]
        click.echo(f"{v.name:30s} {s['total_return']:+7.1%}  Sharpe {s['sharpe']:5.2f}  "
                   f"max DD {s['max_drawdown']:6.1%}  trades {s['closed_trades']:4d}  "
                   f"invested {inv.mean():5.1%} (max {inv.max():.0%})"
                   + (f"  STOPPED: {r['paused']}" if r["paused"] else ""))
        if rates is not None:
            e = replay(window, signals, v, fund=fund_index(rates, fund_fee))["equity"]
            dd = float((e / e.cummax() - 1).min())
            click.echo(f"{'  + T-bill sweep':30s} {e.iloc[-1] / e.iloc[0] - 1:+7.1%}  "
                       f"{'':13s}  max DD {dd:6.1%}")
        total = sum(r["reasons"].values())
        click.echo("    " + ", ".join(f"{k} {n / total:.0%}"
                                      for k, n in r["reasons"].most_common(5)))


if __name__ == "__main__":
    main()
