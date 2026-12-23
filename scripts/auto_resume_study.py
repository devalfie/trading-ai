"""
What does waiting for Resume cost?

The circuit breaker (3% down on the day, or 10% below the peak) stays tripped
until a person presses Resume, and a replay has nobody to press it. This
compares that with a Resume pressed automatically after a cooling period.
Research only: nothing in the engine changes. Tuning windows only.

    python scripts/auto_resume_study.py --out DIR [--jobs 4]
"""

from __future__ import annotations

import json
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date
from pathlib import Path
from typing import Any

import click
import pandas as pd
from loguru import logger

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import trading_ai.research.arena.engine as arena  # noqa: E402
from trading_ai.engine.decision_engine import DecisionEngine  # noqa: E402
from trading_ai.research.arena.candidates import BUILTINS  # noqa: E402
from trading_ai.research.arena.suites import SUITES, Window  # noqa: E402
from trading_ai.sim.broker import SimBroker  # noqa: E402

FILLS = ("next_open", "next_close")          # the scoreboard's, and the live loop's
COOLING = (0, 1, 5, 20)                      # trading days; 0 = never resumed


def windows() -> list[Window]:
    return [w for s in ("tech4", "etf", "crisis") for w in SUITES[s].windows]


def one(window: Window, fill: str, cooling: int, out: Path) -> dict[str, Any]:
    logger.remove()
    trips: list[str] = []
    waited: dict[str, Any] = {"days": 0, "last": None}
    real_pause, real_check = DecisionEngine.pause, DecisionEngine.check_risk
    real_exec, build_tape = SimBroker.set_exec_price, arena.window_tape
    tape: dict[str, pd.DataFrame] = {}

    def pause(engine: DecisionEngine, reason: str = "manual") -> None:
        trips.append(f"{engine._now().date()} {reason}")
        waited.update(days=0, last=engine._now().date())
        real_pause(engine, reason)

    def check_risk(engine: DecisionEngine) -> str | None:
        today: date = engine._now().date()
        breaker = (engine.pause_reason or "").startswith("circuit breaker")
        if cooling and breaker and today != waited["last"]:
            waited.update(days=waited["days"] + 1, last=today)
            if waited["days"] >= cooling:
                engine.resume()
        return real_check(engine)

    def keep_tape(*a: Any, **k: Any) -> dict[str, pd.DataFrame]:
        tape.update(build_tape(*a, **k))
        return tape

    def set_exec_price(broker: SimBroker, symbol: str, price: float | None) -> None:
        if fill == "next_close" and price is not None:
            df = tape[symbol]
            assert broker._clock is not None
            price = float(df["close"].iloc[df.index.searchsorted(broker._clock(), side="right")])
        real_exec(broker, symbol, price)

    DecisionEngine.pause, DecisionEngine.check_risk = pause, check_risk  # type: ignore[method-assign]
    SimBroker.set_exec_price = set_exec_price  # type: ignore[method-assign]
    arena.window_tape = keep_tape
    run = arena.run_window(window, BUILTINS["champion"])
    eq = run.equity
    years = (eq.index[-1] - eq.index[0]).days / 365.25
    doc = {"window": window.name, "fill": fill, "cooling": cooling, "trips": trips,
           "cagr": float((eq.iloc[-1] / eq.iloc[0]) ** (1 / years) - 1),
           "max_dd": float((eq / eq.cummax() - 1).min()),
           "orders": sum(o.status == "filled" for o in run.orders)}
    (out / f"{window.name}--{fill}--{cooling}.json").write_text(json.dumps(doc), encoding="utf-8")
    return doc


@click.command()
@click.option("--out", type=click.Path(path_type=Path), required=True)
@click.option("--jobs", default=4, show_default=True)
def main(out: Path, jobs: int) -> None:
    out.mkdir(parents=True, exist_ok=True)

    def run_all(todo: list[tuple[Window, str, int]]) -> None:
        todo = [t for t in todo if not (out / f"{t[0].name}--{t[1]}--{t[2]}.json").exists()]
        with ProcessPoolExecutor(jobs, max_tasks_per_child=1) as pool:
            for f in as_completed([pool.submit(one, *t, out) for t in todo]):
                d = f.result()
                click.echo(f"{d['window']} {d['fill']} cooling={d['cooling']} "
                           f"trips={len(d['trips'])}")

    def saved() -> list[dict[str, Any]]:
        return [json.loads(p.read_text(encoding="utf-8")) for p in out.glob("*--*.json")]

    run_all([(w, f, 0) for f in FILLS for w in windows()])
    # A run that never tripped is the same whatever the cooling period.
    tripped = {(d["window"], d["fill"]) for d in saved() if d["cooling"] == 0 and d["trips"]}
    run_all([(w, f, c) for f in FILLS for w in windows() for c in COOLING[1:]
             if (w.name, f) in tripped])

    docs = saved()
    click.echo(f"\n{len(tripped)} of {len(windows()) * len(FILLS)} replays tripped the breaker")
    for d in sorted(docs, key=lambda d: (d["fill"], d["window"], d["cooling"])):
        if (d["window"], d["fill"]) in tripped:
            click.echo(f"{d['fill']:11s}{d['window']:18s}cooling={d['cooling']:<3d}"
                       f"CAGR {d['cagr']:+7.2%}  worst {d['max_dd']:6.1%}  orders {d['orders']:4d}"
                       f"  trips {len(d['trips'])}: {d['trips'][:2]}")


if __name__ == "__main__":
    main()
