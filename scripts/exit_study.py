#!/usr/bin/env python
"""
Exit and short-side variants on past daily prices, through the live engine.

    python scripts/exit_study.py --csv prices.csv --window tune
    python scripts/exit_study.py --csv prices.csv --window tune --only base,no_short

Each variant is replayed by the production engine (as ``backtest_report.py``
does); only the exit rules or the short-side filter differ. Indicator values
depend on the bars alone, so they are computed once per bar and reused by every
variant. Results match an uncached run exactly.

Pick variants on ``tune`` (to 2008-12). ``holdout`` (2009-01 on) is for one
final check of one candidate: running a sweep there turns it into tuning data.
See docs/research-log.md, X1-01.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import replace
from multiprocessing import Pool
from pathlib import Path
from typing import Any

import click
import pandas as pd
from loguru import logger

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).parent))

import backtest_report as report  # noqa: E402

from trading_ai.brokers.paper import CommissionModel  # noqa: E402
from trading_ai.core.models import OrderSide, Signal, SignalDirection, TimeFrame  # noqa: E402
from trading_ai.engine import signal_generator as sg  # noqa: E402
from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig  # noqa: E402
from trading_ai.engine.exits import ExitManager  # noqa: E402
from trading_ai.indicators import volatility  # noqa: E402
from trading_ai.sim import FixedSlippage, SimRunner  # noqa: E402
from trading_ai.sim.backtest import round_trips  # noqa: E402
from trading_ai.strategies.adapter import StrategySignalAdapter  # noqa: E402
from trading_ai.strategies.registry import StrategySpec, default_registry  # noqa: E402

SPLIT = pd.Timestamp("2009-01-01", tz="UTC")
CAPITAL = 100_000.0
MAX_HISTORY = 400
NO_TARGET = 50.0  # target 50x further away = never reached

# stop / tp scale the live ATR distances; trail_r is in initial-stop distances;
# time is in bars; breakeven_r moves the stop to entry after that many R of
# profit. An s_ prefix applies to shorts only.
EXITS: dict[str, dict[str, float]] = {
    "stop.75": {"stop": .75}, "stop1.5_tp1.5": {"stop": 1.5, "tp": 1.5},
    "stop2_tp2": {"stop": 2, "tp": 2}, "tp.75": {"tp": .75}, "tp1.5": {"tp": 1.5},
    "tp2": {"tp": 2}, "tp_none": {"tp": NO_TARGET},
    "trail1R": {"trail_r": 1, "tp": NO_TARGET}, "trail1.5R": {"trail_r": 1.5, "tp": NO_TARGET},
    "trail2R": {"trail_r": 2, "stop": 2, "tp": NO_TARGET},
    "trail3R": {"trail_r": 3, "stop": 3, "tp": NO_TARGET}, "trail1R_keep_tp": {"trail_r": 1},
    "trail10%": {"trail_pct": .10, "tp": NO_TARGET},
    "time5": {"time": 5}, "time10": {"time": 10}, "time20": {"time": 20}, "time40": {"time": 40},
    "be1R": {"breakeven_r": 1}, "be1R_no_tp": {"breakeven_r": 1, "tp": NO_TARGET},
}
SHORTS: dict[str, dict[str, float]] = {
    "no_short": {"no_short": 1}, "s_sma200": {"s_sma": 200}, "s_sma100": {"s_sma": 100},
    "s_mom252": {"s_mom": 252}, "s_mom126": {"s_mom": 126},
    "s_conf.60": {"s_conf": .60}, "s_conf.65": {"s_conf": .65},
    "s_stop.5": {"s_stop": .5}, "s_stop.75": {"s_stop": .75}, "s_tp.75": {"s_tp": .75},
    "s_time3": {"s_time": 3}, "s_time5": {"s_time": 5},
    "s_time7": {"s_time": 7}, "s_time10": {"s_time": 10},
}
_WITHOUT_SHORTS: dict[str, dict[str, float]] = {
    "tp1.5": {"tp": 1.5}, "tp2": {"tp": 2}, "tp3": {"tp": 3}, "tp_none": {"tp": NO_TARGET},
    "be1R_no_tp": {"breakeven_r": 1, "tp": NO_TARGET}, "be1R_tp2": {"breakeven_r": 1, "tp": 2},
    "trail1.5R": {"trail_r": 1.5, "tp": NO_TARGET},
    **{f"trail{p}%": {"trail_pct": p / 100, "tp": NO_TARGET} for p in (8, 10, 12, 15)},
    **{f"time{n}": {"time": n} for n in (3, 4, 5, 6, 7, 10, 20, 40, 60)},
    "tp_none_time40": {"tp": NO_TARGET, "time": 40},
}
COMBOS = {f"no_short+{k}": {"no_short": 1.0, **v} for k, v in _WITHOUT_SHORTS.items()}
VARIANTS: dict[str, dict[str, float]] = {"base": {}, **EXITS, **SHORTS, **COMBOS}

# ── indicator cache ──────────────────────────────────────────

_CACHE: dict[Any, Any] = {}
TAIL = 145  # signal_generator's history bars plus its outcome horizon


def _memo(name: str, fn: Callable[..., Any]) -> Callable[..., Any]:
    def cached(df: pd.DataFrame, *args: Any) -> Any:
        key = (name, df.index[-1].value, len(df), float(df["close"].iloc[-1]), args)
        if key not in _CACHE:
            out = fn(df, *args)
            # Callers read the last row; the hit-rates also read a short tail.
            _CACHE[key] = out.iloc[-TAIL:] if hasattr(out, "iloc") else out
        return _CACHE[key]
    return cached


def _install_cache() -> None:
    logger.remove()
    for n in ("trend_score", "momentum_score", "volume_score", "statistical_edge",
              "breakout_signal", "liquidity_sweeps"):
        setattr(sg, n, _memo(n, getattr(sg, n)))
    volatility.atr = _memo("atr", volatility.atr)
    detector: Any = sg.RuleBasedRegimeDetector
    detect = _memo("regime", lambda df, _raw=detector.detect: _raw(detector(), df))
    detector.detect = lambda _self, df: detect(df)


# ── variants ─────────────────────────────────────────────────

class StudyExits(ExitManager):
    """Live exits plus the rules under study."""

    def __init__(self, rules: dict[str, float]) -> None:
        super().__init__()
        self.rules = rules
        self._bars: dict[str, int] = {}
        self._entry: dict[str, tuple[float, float]] = {}   # entry price, stop distance

    def set_levels(self, symbol: str, side: OrderSide, entry_price: float | None,
                   stop_loss: float | None, take_profit: float | None,
                   broker_managed: bool = False) -> None:
        super().set_levels(symbol, side, entry_price, stop_loss, take_profit, broker_managed)
        lv = self.levels(symbol)
        if lv is None or entry_price is None or stop_loss is None:
            return
        risk = abs(entry_price - stop_loss)
        self._bars[symbol], self._entry[symbol] = 0, (entry_price, risk)
        if "trail_r" in self.rules:
            lv.trail_pct = self.rules["trail_r"] * risk / entry_price
        elif "trail_pct" in self.rules:
            lv.trail_pct = self.rules["trail_pct"]

    def check(self, positions: Any, price_of: Any, close: Any) -> list[str]:
        closed = super().check(positions, price_of, close)
        for pos in positions:
            lv = self.levels(pos.symbol)
            if lv is None or pos.symbol in closed or pos.symbol not in self._entry:
                continue
            self._bars[pos.symbol] += 1
            entry, risk = self._entry[pos.symbol]
            short = lv.side == "sell"
            gain = (price_of(pos.symbol) - entry) * (-1 if short else 1)
            if "breakeven_r" in self.rules and gain >= self.rules["breakeven_r"] * risk:
                stop = lv.stop_loss if lv.stop_loss is not None else entry
                lv.stop_loss = min(stop, entry) if short else max(stop, entry)
            limit = self.rules.get("s_time" if short else "time", self.rules.get("time"))
            if limit and self._bars[pos.symbol] >= limit:
                close(pos.symbol, f"time stop after {limit:g} bars")
                closed.append(pos.symbol)
        return closed


class StudySignals:
    """Live composite with scaled exits and an optional filter on new shorts."""

    def __init__(self, inner: StrategySignalAdapter, rules: dict[str, float]) -> None:
        self._inner = inner
        self._rules = rules

    def generate(self, df_primary: pd.DataFrame, **kw: Any) -> Signal | None:
        sig = self._inner.generate(df_primary, **kw)
        if self._rules.get("probe") or sig is None or sig.entry_price is None:
            return None
        r, entry, short = self._rules, sig.entry_price, sig.direction == SignalDirection.SHORT
        if short and self._blocked(sig, df_primary["close"]):
            # Zero confidence: refused as an entry, but it still closes a long.
            sig = replace(sig, confidence=0.0)
        stop_x = r.get("stop", 1) * (r.get("s_stop", 1) if short else 1)
        tp_x = r.get("tp", 1) * (r.get("s_tp", 1) if short else 1)
        if (stop_x, tp_x) != (1, 1) and sig.stop_loss and sig.take_profit:
            stop = entry + (sig.stop_loss - entry) * stop_x
            target = max(entry + (sig.take_profit - entry) * tp_x, entry * 0.01)
            sig = replace(sig, stop_loss=stop, take_profit=target,
                          risk_reward=abs(target - entry) / abs(stop - entry))
        return sig

    def _blocked(self, sig: Signal, close: pd.Series) -> bool:
        r, last = self._rules, float(close.iloc[-1])
        if r.get("no_short") or sig.confidence < r.get("s_conf", 0):
            return True
        if "s_sma" in r and last > close.tail(int(r["s_sma"])).mean():
            return True
        lag = int(r.get("s_mom", 0))
        return bool(lag and len(close) > lag and last > close.iloc[-1 - lag])


# ── running ──────────────────────────────────────────────────

def window(csv: Path, symbols: list[str], name: str) -> tuple[dict[str, pd.DataFrame], int]:
    """Bars and warm-up length for a window; holdout keeps earlier bars as history only."""
    tape = report.load_csv(csv, symbols)
    index = sorted(set().union(*(df.index for df in tape.values())))
    split = pd.DatetimeIndex(index).searchsorted(SPLIT)
    if name == "tune":
        return {s: df[df.index < SPLIT] for s, df in tape.items()}, 260
    if name == "holdout":
        warmup = min(split, MAX_HISTORY + 50)
        return {s: df[df.index >= index[split - warmup]] for s, df in tape.items()}, warmup
    return tape, 260


def replay(tape: dict[str, pd.DataFrame], warmup: int,
           rules: dict[str, float]) -> tuple[pd.Series, pd.DataFrame, int]:
    reg = default_registry()
    spec = StrategySpec(id="composite", kind="composite",
                        params={"min_composite_score": report.LIVE_THRESHOLD})

    def factory(broker: Any, clock: Any) -> DecisionEngine:
        gens = {s: StudySignals(StrategySignalAdapter(reg.build(spec, s), s), rules) for s in tape}
        # allow_short on: the study's own filter decides, so "base" is the pre-X1 engine.
        return DecisionEngine(broker, gens,  # type: ignore[arg-type]
                              config=EngineConfig(primary_timeframe=TimeFrame.D1, allow_short=True),
                              initial_capital=CAPITAL, clock=clock, exits=StudyExits(rules))

    res = SimRunner(factory, timeframe=TimeFrame.D1, initial_capital=CAPITAL,
                    commission=CommissionModel(pct_fee=5 / 10_000), slippage=FixedSlippage(bps=2),
                    fill_timing="next_open", warmup_bars=warmup, max_history=MAX_HISTORY).run(tape)
    if res.errors:
        raise RuntimeError(f"replay errors: {res.errors[:3]}")
    equity = res.equity.astype(float)
    equity.index = pd.DatetimeIndex(equity.index)
    return equity, round_trips(res.orders), len(res.orders)


def _probe(job: tuple[Path, str, str]) -> dict[Any, Any]:
    csv, symbol, name = job
    tape, warmup = window(csv, [symbol], name)
    replay(tape, warmup if name == "holdout" else 50, {"probe": 1})   # evaluates every bar
    return _CACHE


def _load_cache(values: dict[Any, Any]) -> None:
    _install_cache()
    _CACHE.update(values)


def _variant(job: tuple[Path, list[str], str, str]) -> tuple[str, dict[str, Any]]:
    csv, symbols, name, variant = job
    tape, warmup = window(csv, symbols, name)
    equity, trades, orders = replay(tape, warmup, VARIANTS[variant])
    s = report.stats(equity, trades, orders, CAPITAL)
    by_side = trades.groupby("side").pnl.sum() if len(trades) else {}
    return variant, {
        "return %": 100 * s["total_return"], "sharpe": s["sharpe"],
        "max dd %": 100 * s["max_drawdown"], "trades": len(trades),
        "pf": s.get("profit_factor", 0.0), "long pnl": by_side.get("buy", 0.0),
        "shorts": s.get("shorts", 0), "short pnl": by_side.get("sell", 0.0),
    }


@click.command()
@click.option("--csv", "csv_path", type=click.Path(exists=True, path_type=Path), required=True)
@click.option("--symbols", default="AAPL,MSFT,IBM,GOOG", show_default=True)
@click.option("--window", "name", type=click.Choice(["tune", "holdout", "all"]), default="tune",
              show_default=True)
@click.option("--only", default=None, help="Comma-separated variant names (default: all on tune)")
@click.option("--jobs", default=4, show_default=True)
def main(csv_path: Path, symbols: str, name: str, only: str | None, jobs: int) -> None:
    names = only.split(",") if only else list(VARIANTS)
    if unknown := [n for n in names if n not in VARIANTS]:
        raise click.ClickException(f"unknown variants: {', '.join(unknown)}")
    if name == "holdout" and not only:
        raise click.ClickException("name your final candidate with --only; don't sweep the holdout")
    syms = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    values: dict[Any, Any] = {}
    with Pool(jobs, _install_cache) as pool:
        for part in pool.imap_unordered(_probe, [(csv_path, s, name) for s in syms], chunksize=1):
            values.update(part)
    with Pool(jobs, _load_cache, (values,)) as pool:
        rows = dict(pool.imap(_variant, [(csv_path, syms, name, v) for v in names]))
    click.echo(pd.DataFrame(rows).T.round(2).to_string())


if __name__ == "__main__":
    main()
