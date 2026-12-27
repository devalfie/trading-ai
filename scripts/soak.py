#!/usr/bin/env python
"""
scripts/soak.py — run the whole trading stack for many cycles, fast.

Builds the same in-process stack as the end-to-end tests (tests/e2e/harness.py:
paper broker, decision engine, risk gate, circuit breaker, exits, SQLite
history, reconciliation, simulated funding, phone API), then runs N cycles
back-to-back with no sleeping. Prices are synthetic with random shocks and
gaps; signals are random; an "operator" randomly deposits, withdraws, pauses,
resumes, kills and restarts the process on the same database.

After every cycle it checks the system-wide invariants (funding ledger sums
to zero, recorded positions == broker positions, unique client ids, cash
conservation, balance snapshot == equity, every control action audited).

Exits 0 if nothing broke, 1 if any invariant was violated or a cycle raised.

    python scripts/soak.py                       # 500 cycles, seed 1
    python scripts/soak.py --cycles 5000 --seed 7 --restart-every 250
    python scripts/soak.py --allow-short         # exercises paper shorts
    python scripts/soak.py --json soak.json      # machine-readable report

Never touches the network or a real database: it uses a temporary SQLite
file unless --db is given.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import statistics
import sys
import tempfile
import time
import traceback
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

# Simulated hours pass in seconds: the real-time write rate limit on the phone
# API would otherwise refuse the operator's actions. Lockout stays on.
os.environ.setdefault("TRADING_API_WRITE_RATE_PER_MINUTE", "1000000")
os.environ.setdefault("TRADING_API_WRITE_BURST", "100000")
os.environ["TRADING_AI_DATA_PROVIDER"] = "synthetic"

from tests.e2e.harness import (  # noqa: E402
    PriceFeed,
    RandomGenerator,
    Stack,
    StackConfig,
    check_invariants,
)
from trading_ai.risk.limits import TradingLimits  # noqa: E402
from trading_ai.storage import schema as storage_schema  # noqa: E402


@dataclass
class Report:
    cycles: int = 0
    seed: int = 0
    symbols: list[str] = field(default_factory=list)
    signals: int = 0
    orders: int = 0
    fills: int = 0
    trades: int = 0
    exits: int = 0
    breaker_trips: int = 0
    reconciliation_pauses: int = 0
    pauses: int = 0
    resumes: int = 0
    kills: int = 0
    deposits: int = 0
    withdrawals: int = 0
    transfers_refused: int = 0
    restarts: int = 0
    shocks: int = 0
    pause_reasons: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    violations: dict[str, int] = field(default_factory=dict)
    first_violation: dict[str, Any] | None = None
    start_equity: float = 0.0
    end_equity: float = 0.0
    net_deposits: float = 0.0
    cycle_ms_p50: float = 0.0
    cycle_ms_p95: float = 0.0
    cycle_ms_max: float = 0.0
    wall_seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return not self.errors and not self.violations


def _check(rep: Report, cycle: int, problems: list[str]) -> None:
    for problem in problems:
        kind = problem.split(":", 1)[0]
        rep.violations[kind] = rep.violations.get(kind, 0) + 1
        if rep.first_violation is None:
            rep.first_violation = {"cycle": cycle, "problem": problem}


def run(args: argparse.Namespace) -> Report:
    rng = random.Random(args.seed)
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    db = args.db or str(Path(tempfile.mkdtemp(prefix="soak-")) / "soak.db")
    db_url = f"sqlite:///{db}"
    cfg = StackConfig(symbols=symbols, capital=args.capital, paper_book="soak",
                      allow_short=args.allow_short, use_service=not args.loop,
                      # Order-rate limits count wall-clock minutes/days, but a soak
                      # squeezes weeks of bars into seconds: lift them, or the run
                      # stops trading after 200 orders and tests nothing after.
                      limits=TradingLimits(max_orders_per_minute=1_000_000,
                                           max_orders_per_day=1_000_000))
    if args.smart_exec:
        # TRADING_EXEC_MODE=smart: every order a 5-slice TWAP of marketable
        # limits, a slice a minute; 3 worker ticks 30 s apart per cycle, so
        # orders stay half filled across cycles, kills, pauses and restarts.
        from datetime import UTC, datetime, timedelta

        from trading_ai.execution import ExecutionConfig

        class _ExecClock:
            def __init__(self) -> None:
                self.now = datetime(2026, 1, 5, 15, 0, tzinfo=UTC)

            def __call__(self) -> datetime:
                return self.now

            def advance(self, **kw: float) -> None:
                self.now += timedelta(**kw)

        cfg.smart_exec = ExecutionConfig(mode="smart", twap_min_notional=1_000.0,
                                         twap_slices=5, twap_interval_s=60.0,
                                         limit_timeout_s=20.0, tick_interval_s=30.0)
        cfg.exec_clock = _ExecClock()

    def make_stack() -> Stack:
        return Stack(db_url, cfg, generator_factory=lambda sym: RandomGenerator(
            sym, rng, p_signal=args.p_signal, allow_short=args.allow_short))

    rep = Report(seed=args.seed, symbols=symbols)
    feed = PriceFeed(symbols, seed=args.seed, bar_vol=args.bar_vol)
    controls: Counter[str] = Counter()
    stack = make_stack()
    rep.start_equity = stack.broker.get_account().equity
    was_tripped = False
    paused_for = 0  # cycles the engine has been paused by the system
    timings: list[float] = []
    t_start = time.perf_counter()

    for i in range(1, args.cycles + 1):
        try:
            # ── market: occasional shock/gap on one symbol ──
            moves: dict[str, float] = {}
            if rng.random() < args.shock_prob:
                sym = rng.choice(symbols)
                moves[sym] = rng.choice([-1, 1]) * rng.uniform(0.03, args.max_gap)
                rep.shocks += 1

            t0 = time.perf_counter()
            res = stack.cycle(feed, moves)
            timings.append((time.perf_counter() - t0) * 1000)
            _check(rep, i, check_invariants(stack, args.capital, controls))
            rep.signals += len(res.signals)
            rep.exits += len(res.exits)
            if res.tripped and not was_tripped:  # count trips, not tripped cycles
                rep.breaker_trips += 1
            was_tripped = bool(res.tripped)

            # ── operator ──
            status = stack.get("/api/v1/status")
            if status["paused"]:
                paused_for += 1
                reason = status["pause_reason"] or ""
                if paused_for == 1:
                    key = reason.split(":", 1)[0].strip()[:40] or "unknown"
                    rep.pause_reasons[key] = rep.pause_reasons.get(key, 0) + 1
                    if "reconciliation" in reason:
                        rep.reconciliation_pauses += 1
                # Someone looks at the phone after a while and resumes.
                if paused_for >= args.resume_after:
                    stack.resume()
                    controls["control.resume"] += 1
                    rep.resumes += 1
                    paused_for = 0
            else:
                paused_for = 0
                r = rng.random()
                if r < args.p_kill:
                    stack.kill("soak kill")
                    controls["control.kill"] += 1
                    rep.kills += 1
                elif r < args.p_kill + args.p_pause:
                    stack.pause("soak pause")
                    controls["control.pause"] += 1
                    rep.pauses += 1

            r = rng.random()
            if r < args.p_deposit:
                if _transfer(stack, "deposit", round(rng.uniform(50, 5_000), 2)):
                    rep.deposits += 1
                else:
                    rep.transfers_refused += 1
            elif r < args.p_deposit + args.p_withdraw:
                if _transfer(stack, "withdrawal", round(rng.uniform(10, 500), 2)):
                    rep.withdrawals += 1
                else:
                    rep.transfers_refused += 1

            # ── invariants ──
            _check(rep, i, check_invariants(stack, args.capital, controls, snapshot=False))

            # ── restart the "process" on the same database ──
            if args.restart_every and i % args.restart_every == 0 and i < args.cycles:
                stack.stop()
                stack = make_stack()
                rep.restarts += 1
                if not stack.startup_report.ok:
                    rep.violations["restart"] = rep.violations.get("restart", 0) + 1
                    if rep.first_violation is None:
                        rep.first_violation = {"cycle": i, "problem": "restart: " + "; ".join(
                            stack.startup_report.issues())}
        except Exception as exc:  # noqa: BLE001
            rep.errors.append(f"cycle {i}: {type(exc).__name__}: {exc}")
            if args.verbose:
                traceback.print_exc()
            if len(rep.errors) >= 10:
                break
        rep.cycles = i
        if args.fail_fast and not rep.ok:
            break
        if args.progress and i % args.progress == 0:
            print(f"  cycle {i:>6}  equity {stack.broker.get_account().equity:>12,.2f}  "
                  f"violations {sum(rep.violations.values())}", file=sys.stderr)

    rep.wall_seconds = round(time.perf_counter() - t_start, 2)
    rep.end_equity = round(stack.broker.get_account().equity, 2)
    rep.net_deposits = stack.funding_store.balances().get("cash", 0) / 100.0
    with stack.store.engine.connect() as conn:
        rep.orders = len(conn.execute(storage_schema.orders.select()).all())
        rep.fills = len(conn.execute(storage_schema.fills.select()).all())
        rep.trades = len(conn.execute(storage_schema.trades.select()).all())
    if timings:
        ordered = sorted(timings)
        rep.cycle_ms_p50 = round(statistics.median(ordered), 2)
        rep.cycle_ms_p95 = round(ordered[int(0.95 * (len(ordered) - 1))], 2)
        rep.cycle_ms_max = round(ordered[-1], 2)
        if args.max_cycle_ms and rep.cycle_ms_p95 > args.max_cycle_ms:
            rep.violations["timing"] = 1
            rep.first_violation = rep.first_violation or {
                "cycle": None, "problem": f"timing: p95 {rep.cycle_ms_p95} ms "
                                          f"> {args.max_cycle_ms} ms"}
    stack.stop()
    return rep


def _transfer(stack: Stack, direction: str, amount: float) -> bool:
    """True if the phone's request+confirm flow settled; False if refused by a limit."""
    try:
        return bool(stack.transfer(direction, amount)["status"] == "settled")
    except AssertionError:
        return False


def _print(rep: Report) -> None:
    print("\nSoak test report")
    print("────────────────")
    print(f"cycles      {rep.cycles}  (seed {rep.seed}, symbols {', '.join(rep.symbols)})")
    print(f"trading     {rep.signals} signals, {rep.orders} orders, {rep.fills} fills, "
          f"{rep.trades} closed trades, {rep.exits} protective exits")
    print(f"safety      {rep.breaker_trips} breaker trips, {rep.reconciliation_pauses} "
          f"reconciliation pauses, {rep.kills} kills, {rep.pauses} pauses, "
          f"{rep.resumes} resumes")
    if rep.pause_reasons:
        print("paused by   " + ", ".join(f"{k} ×{n}" for k, n in sorted(rep.pause_reasons.items())))
    print(f"funding     {rep.deposits} deposits, {rep.withdrawals} withdrawals, "
          f"{rep.transfers_refused} refused, net {rep.net_deposits:+,.2f}")
    print(f"process     {rep.restarts} restarts, {rep.shocks} price shocks")
    print(f"equity      {rep.start_equity:,.2f} → {rep.end_equity:,.2f}")
    print(f"timing      per cycle p50 {rep.cycle_ms_p50} ms, p95 {rep.cycle_ms_p95} ms, "
          f"max {rep.cycle_ms_max} ms; total {rep.wall_seconds} s")
    if rep.ok:
        print("result      PASS: no invariant violations")
        return
    print("result      FAIL")
    for kind, n in sorted(rep.violations.items()):
        print(f"  violation {kind}: {n} failed check(s)")
    if rep.first_violation:
        print(f"  first     cycle {rep.first_violation['cycle']}: "
              f"{rep.first_violation['problem']}")
    for err in rep.errors:
        print(f"  error     {err}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--cycles", type=int, default=500)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--symbols", default="AAPL,MSFT,NVDA")
    p.add_argument("--capital", type=float, default=100_000.0)
    p.add_argument("--db", default=None, help="SQLite file (default: a temp file)")
    p.add_argument("--restart-every", type=int, default=100,
                   help="restart the stack on the same DB every K cycles (0 = never)")
    p.add_argument("--loop", action="store_true",
                   help="drive cycles through the old main.run loop body instead of "
                        "runtime.TradingService.run_cycle (what main.run uses)")
    p.add_argument("--service", action="store_true", help=argparse.SUPPRESS)  # now the default
    p.add_argument("--smart-exec", action="store_true",
                   help="wrap the broker in smart execution (TWAP slices across cycles)")
    p.add_argument("--allow-short", action="store_true",
                   help="also emit short signals (paper shorts)")
    p.add_argument("--p-signal", type=float, default=0.15, help="signal chance per symbol/cycle")
    p.add_argument("--bar-vol", type=float, default=0.006, help="normal per-bar volatility")
    p.add_argument("--shock-prob", type=float, default=0.05, help="chance of a gap per cycle")
    p.add_argument("--max-gap", type=float, default=0.15, help="largest gap, e.g. 0.15 = 15%%")
    p.add_argument("--p-deposit", type=float, default=0.02)
    p.add_argument("--p-withdraw", type=float, default=0.01)
    p.add_argument("--p-pause", type=float, default=0.01)
    p.add_argument("--p-kill", type=float, default=0.002)
    p.add_argument("--resume-after", type=int, default=5,
                   help="cycles before the operator resumes a paused engine")
    p.add_argument("--max-cycle-ms", type=float, default=0.0,
                   help="fail if p95 cycle time exceeds this (0 = no limit)")
    p.add_argument("--fail-fast", action="store_true", help="stop at the first violation")
    p.add_argument("--json", default=None, help="also write the report as JSON here")
    p.add_argument("--progress", type=int, default=0, help="print a line every K cycles")
    p.add_argument("--verbose", action="store_true", help="show engine logs and tracebacks")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    # A redirected Windows console is cp1252, which cannot print the report's rules.
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(errors="replace")
    args = parse_args(argv)
    if not args.verbose:
        logging.disable(logging.CRITICAL)
        try:
            from loguru import logger
            logger.remove()
        except ImportError:
            pass
    rep = run(args)
    _print(rep)
    if args.json:
        Path(args.json).write_text(json.dumps({**asdict(rep), "ok": rep.ok}, indent=2,
                                              default=str), encoding="utf-8")
    return 0 if rep.ok else 1


if __name__ == "__main__":
    sys.exit(main())
