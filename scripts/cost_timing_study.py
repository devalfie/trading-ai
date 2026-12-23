"""
How much return do order costs and fill timing give up?

Replays the shipped engine on the tuning windows only, changing one thing at a
time: commission and slippage, and when a decision fills. ``next close`` is what
the live daily schedule does (it decides on finished bars shortly before the
close); ``next open`` is what the scoreboard assumes.

Also estimates, from each base run's own fills, what a day limit order at the
decision close (market at the close if it never trades) would have saved against
a market order at the next open. Orders are re-priced, not re-simulated.

    python scripts/cost_timing_study.py --out DIR [--jobs 4]

Finished runs in DIR are kept, so an interrupted study carries on.
"""

from __future__ import annotations

import json
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import click
import pandas as pd
from loguru import logger

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import trading_ai.research.arena.engine as arena  # noqa: E402
from trading_ai.research.arena.candidates import BUILTINS  # noqa: E402
from trading_ai.research.arena.scoring import score  # noqa: E402
from trading_ai.research.arena.suites import SUITES, Window  # noqa: E402
from trading_ai.sim.broker import SimBroker  # noqa: E402

# name -> (commission bps, slippage bps, fill)
VARIANTS: dict[str, tuple[float, float, str]] = {
    "scoreboard: 5+2 bps, next open": (5, 2, "next_open"),
    "commission-free: 0+2 bps": (0, 2, "next_open"),
    "no costs at all": (0, 0, "next_open"),
    "poor fills: 5+10 bps": (5, 10, "next_open"),
    "fill at the decision close": (5, 2, "close"),
    "fill at the next close (live)": (5, 2, "next_close"),
}
BASE = next(iter(VARIANTS))


def windows() -> list[Window]:
    return [*SUITES["tech4"].windows, *SUITES["etf"].windows]


def limit_saving(orders: list[Any], tape: dict[str, pd.DataFrame]) -> list[float]:
    """Per filled order, bps saved by a day limit at the decision close instead
    of a market order at the next open (negative = the limit did worse)."""
    saved = []
    for o in orders:
        if o.status != "filled":
            continue
        df = tape[o.symbol]
        i = df.index.searchsorted(o.time, side="right")
        if i == 0 or i >= len(df):
            continue
        limit = float(df["close"].iloc[i - 1])
        bar = df.iloc[i]
        sign = 1.0 if o.side == "buy" else -1.0
        if sign * (bar["open"] - limit) <= 0:
            price = bar["open"]                      # marketable at the open
        elif sign * ((bar["low"] if o.side == "buy" else bar["high"]) - limit) <= 0:
            price = limit
        else:
            price = bar["close"]                     # never traded: take the close
        saved.append(float(sign * (bar["open"] - price) / bar["open"] * 10_000))
    return saved


def one(variant: str, window: Window, out: Path) -> str:
    logger.remove()
    commission, slippage, fill = VARIANTS[variant]
    arena.COMMISSION_BPS, arena.SLIPPAGE_BPS = commission, slippage
    tape: dict[str, pd.DataFrame] = {}
    build_tape = arena.window_tape

    def keep_tape(*a: Any, **k: Any) -> dict[str, pd.DataFrame]:
        tape.update(build_tape(*a, **k))
        return tape

    real = SimBroker.set_exec_price

    def set_exec_price(broker: SimBroker, symbol: str, price: float | None) -> None:
        if fill == "close":
            price = None
        elif fill == "next_close" and price is not None:
            df = tape[symbol]
            assert broker._clock is not None
            price = float(df["close"].iloc[df.index.searchsorted(broker._clock(), side="right")])
        real(broker, symbol, price)

    arena.window_tape = keep_tape
    SimBroker.set_exec_price = set_exec_price  # type: ignore[method-assign]
    run = arena.run_window(window, BUILTINS["champion"])
    eq = run.equity
    years = (eq.index[-1] - eq.index[0]).days / 365.25
    s = score(run)
    doc = {"variant": variant, "window": window.name,
           "cagr": float((eq.iloc[-1] / eq.iloc[0]) ** (1 / years) - 1),
           "max_dd": float((eq / eq.cummax() - 1).min()), "sharpe": s["sharpe"],
           "orders": sum(o.status == "filled" for o in run.orders), "errors": len(run.errors),
           "limit_saving_bps": limit_saving(run.orders, run.tape) if variant == BASE else []}
    (out / f"{window.name}--{list(VARIANTS).index(variant)}.json").write_text(
        json.dumps(doc), encoding="utf-8")
    return f"{window.name} | {variant} done"


@click.command()
@click.option("--out", type=click.Path(path_type=Path), required=True)
@click.option("--jobs", default=4, show_default=True)
def main(out: Path, jobs: int) -> None:
    out.mkdir(parents=True, exist_ok=True)
    todo = [(v, w, out) for i, v in enumerate(VARIANTS) for w in windows()
            if not (out / f"{w.name}--{i}.json").exists()]
    with ProcessPoolExecutor(jobs, max_tasks_per_child=1) as pool:
        for f in as_completed([pool.submit(one, *t) for t in todo]):
            click.echo(f.result())
    docs = [json.loads(p.read_text(encoding="utf-8")) for p in out.glob("*--*.json")]
    frame = pd.DataFrame(docs)
    order = list(VARIANTS)
    for key in ("cagr", "sharpe", "max_dd", "orders"):
        t = frame.pivot(index="variant", columns="window", values=key).loc[order]
        t["mean"] = t.mean(axis=1)
        click.echo(f"\n== {key}\n{t.round(4).to_string()}")
    saved = pd.Series([x for d in docs for x in d["limit_saving_bps"]], dtype=float)
    click.echo(f"\nlimit at decision close vs market at next open: {len(saved)} orders, mean "
               f"{saved.mean():+.1f} bps, median {saved.median():+.1f} bps "
               f"(standard error {saved.sem():.1f})")


if __name__ == "__main__":
    main()
