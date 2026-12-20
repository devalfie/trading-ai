#!/usr/bin/env python
"""
Strategy tournament through the live engine (WS2 sim core).

    python scripts/sim_tournament.py --symbols SPY,QQQ,GLD,TLT --start 2015-01-01
    TRADING_AI_DATA_PROVIDER=alpaca python scripts/sim_tournament.py ...

Every contender trades through ``TradingService.run_cycle`` → ``DecisionEngine``
with the live risk manager, gate, cooldown, daily cap, exits and costs. The
composite threshold is chosen in-sample and every contender is scored
out-of-sample; the deflated Sharpe charges each score for all trials.
``--max-position-pct`` replays the same tournament at other per-trade caps
(evidence only: the live cap is the owner's decision).
See trading_ai.research.tournament; the nightly job runs the same code.
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

import click
from loguru import logger

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from trading_ai.core.models import TimeFrame  # noqa: E402
from trading_ai.data import default_provider  # noqa: E402
from trading_ai.research.tournament import run_tournament  # noqa: E402


@click.command()
@click.option("--symbols", default="SPY,QQQ,GLD,TLT", show_default=True)
@click.option("--start", default="2015-01-01", show_default=True)
@click.option("--end", default=None)
@click.option("--thresholds", default="0.10,0.15,0.25,0.35", show_default=True)
@click.option("--oos-frac", default=0.5, show_default=True)
@click.option("--warmup", default=260, show_default=True)
@click.option("--commission-bps", default=5.0, show_default=True)
@click.option("--slippage-bps", default=2.0, show_default=True)
@click.option("--timing", type=click.Choice(["close", "next_open"]), default="next_open",
              show_default=True)
@click.option("--max-position-pct", default="", help="Comma-separated per-trade caps to "
              "compare, e.g. 0.05,0.10,0.20 (default: the live setting only)")
def main(symbols: str, start: str, end: str | None, thresholds: str, oos_frac: float,
         warmup: int, commission_bps: float, slippage_bps: float, timing: str,
         max_position_pct: str) -> None:
    logger.remove()
    logger.add(sys.stderr, level="ERROR")
    syms = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    provider = default_provider(cache_ttl_seconds=3600, disk_cache=True)
    t0 = datetime.fromisoformat(start)
    t1 = datetime.fromisoformat(end) if end else datetime.utcnow()
    tape = {s: provider.get_bars(s, TimeFrame.D1, start=t0, end=t1) for s in syms}
    tape = {s: df for s, df in tape.items() if len(df) > warmup + 100}
    if not tape:
        raise click.ClickException("no symbol has enough bars")
    caps: list[float | None] = [float(x) for x in max_position_pct.split(",") if x.strip()]
    caps = caps or [None]
    for cap in caps:
        res = run_tournament(tape, thresholds=tuple(float(x) for x in thresholds.split(",")),
                             oos_frac=oos_frac, warmup=warmup, commission_bps=commission_bps,
                             slippage_bps=slippage_bps, fill_timing=timing,  # type: ignore[arg-type]
                             max_position_pct=cap, progress=click.echo)
        cap_txt = "live cap" if cap is None else f"cap {cap:.0%}/trade"
        click.echo(f"\nOOS scoreboard (live engine via sim, {cap_txt}) — {len(tape)} symbols, "
                   f"OOS from {res.split}, fills={timing}, "
                   f"costs={commission_bps:g}+{slippage_bps:g} bps, DSR trials={res.n_trials}")
        click.echo(f"{'strategy':26s} {'return':>8s} {'Sharpe':>7s} {'DSR':>5s} {'max DD':>7s} "
                   f"{'orders':>6s}")
        for s in res.scores:
            click.echo(f"{s.name:26s} {s.ret:+8.1%} {s.sharpe:7.2f} {s.dsr:5.2f} "
                       f"{s.max_dd:7.1%} {s.orders:6d}")
        click.echo(f"{'equal-weight buy & hold':26s} {res.buy_hold:+8.1%}\n")


if __name__ == "__main__":
    main()
