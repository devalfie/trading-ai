"""Write today's intended orders to the hash-chained audit log, before tomorrow opens.

Run once after the US close (and again if it fails): a day already recorded is
left alone, and a run after the next open writes nothing.

The engine arms have no saved state. Each day the live engine is replayed from
the arm's first record to today's close, and the orders it sends on today's bar
are the intents. If the replay and the logged account disagree about what is
held (revised prices, a config change), a ``reconcile`` order closes the gap.
"""

from __future__ import annotations

import math
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
from sqlalchemy.engine import Engine

from trading_ai.core.models import TimeFrame
from trading_ai.funding.store import FundingStore
from trading_ai.research.arena.candidates import Candidate
from trading_ai.research.arena.engine import (
    CAPITAL,
    COMMISSION_BPS,
    MAX_HISTORY,
    SLIPPAGE_BPS,
    WARMUP,
    engine_factory,
    env_overrides,
)
from trading_ai.research.forward.arms import COST_BPS, Benchmark
from trading_ai.research.forward.book import ACTION, Book, DayRecord, next_open, replay
from trading_ai.runtime.calendar import MarketCalendar
from trading_ai.sim import FixedSlippage, SimRunner

SETTLE = timedelta(minutes=30)        # after the close, for the day's bar to be final
LOOKBACK = timedelta(days=900)        # calendar days of history before the first record


class NotRecordedError(RuntimeError):
    """Nothing was written; the message says why."""


@dataclass(frozen=True)
class RecordResult:
    asof: date
    orders: dict[str, list[dict[str, Any]]]
    head: str                          # newest audit hash: keep a copy somewhere else


def completed_session(calendar: MarketCalendar, now: datetime) -> date:
    for back in range(14):
        at = now - timedelta(days=back)
        session = calendar.session_at(at)
        if session is not None and session.close + SETTLE <= now:
            return session.close.date()
    raise NotRecordedError("no finished NYSE session in the last 14 days")


def load_records(engine: Engine) -> list[DayRecord]:
    entries = FundingStore(engine).audit_entries(limit=100_000, action_prefix=ACTION)
    return [DayRecord.from_entry(e) for e in reversed(entries)]


def fetch(provider: Any, symbol: str, start: datetime, asof: date) -> pd.DataFrame:
    """Daily bars up to ``asof``; refuses a symbol whose ``asof`` bar is missing."""
    end = datetime.combine(asof, datetime.max.time())
    try:
        df = provider.get_bars(symbol, TimeFrame.D1, start=start, end=end)
    except Exception as exc:  # any vendor failure means: try again later
        raise NotRecordedError(f"no prices for {symbol}: {exc}") from exc
    df = df.dropna(subset=["open", "high", "low", "close"])
    df = df[df.index.date <= asof]
    if df.empty or df.index[-1].date() != asof:
        raise NotRecordedError(f"{symbol} has no bar for {asof} yet (stale data)")
    if (df[["open", "close"]] <= 0).any().any():
        raise NotRecordedError(f"{symbol} has a zero or negative price")
    return df


def engine_intents(candidate: Candidate, tape: dict[str, pd.DataFrame], start: date,
                   asof: date) -> tuple[list[dict[str, Any]], dict[str, float]]:
    """Orders the engine sends on the ``asof`` bar, and its positions afterwards
    as shares of equity."""
    index = sorted(set().union(*(df.index for df in tape.values())))
    warmup = sum(1 for t in index if t.date() < start)
    if warmup < WARMUP:
        raise NotRecordedError(f"only {warmup} bars of history, the engine needs {WARMUP}")
    # The sim fills at the next open, so it needs one bar after ``asof``. This
    # flat copy is never shown to the engine's decision on ``asof``.
    padded = {}
    for sym, df in tape.items():
        last = df.iloc[[-1]].copy()
        last[["open", "high", "low"]] = last["close"].iloc[0]
        last.index = last.index + timedelta(days=1)
        padded[sym] = pd.concat([df, last])

    brokers: list[Any] = []

    def capture(broker: Any, clock: Any) -> Any:
        brokers.append(broker)
        return engine_factory(list(tape), candidate.resolved_strategies())(broker, clock)

    with env_overrides(candidate.env):
        result = SimRunner(capture, timeframe=TimeFrame.D1, initial_capital=CAPITAL,
                           commission=_commission(), slippage=FixedSlippage(bps=SLIPPAGE_BPS),
                           fill_timing="next_open", warmup_bars=warmup,
                           max_history=MAX_HISTORY).run(padded)
    if any(e.startswith(f"{asof} ") for e in result.errors):
        raise NotRecordedError(f"{candidate.name}: engine error on {asof}: {result.errors[-1]}")
    broker = brokers[0]
    equity = broker.get_account().equity
    weights = {}
    for pos in broker.get_positions():
        sign = 1.0 if pos.side.value == "buy" else -1.0
        close = float(tape[pos.symbol]["close"].iloc[-1])
        weights[pos.symbol] = sign * pos.quantity * close / equity
    sent = [{"symbol": o.symbol, "side": o.side, "quantity": o.quantity, "status": o.status}
            for o in result.orders if o.time.date() == asof]
    return sent, weights


def _commission() -> Any:
    from trading_ai.brokers.paper import CommissionModel
    return CommissionModel(pct_fee=COMMISSION_BPS / 10_000)


def _engine_orders(sent: list[dict[str, Any]], weights: dict[str, float],
                   held: dict[str, float]) -> list[dict[str, Any]]:
    traded = {o["symbol"] for o in sent if o["status"] != "rejected"}
    orders = [{"symbol": s, "weight": round(weights.get(s, 0.0), 6), "reason": "engine"}
              for s in sorted(traded)]
    for sym in sorted((set(weights) | set(held)) - traded):
        if (weights.get(sym, 0.0) > 0) != (held.get(sym, 0.0) > 0) \
                or (weights.get(sym, 0.0) < 0) != (held.get(sym, 0.0) < 0):
            orders.append({"symbol": sym, "weight": round(weights.get(sym, 0.0), 6),
                           "reason": "reconcile"})
    return orders


def _benchmark_orders(bench: Benchmark, book: Book, asof: date) -> list[dict[str, Any]]:
    acct = book.accounts.get(bench.name)
    new_month = bool(book.days) and book.days[-1].strftime("%Y-%m") != asof.strftime("%Y-%m")
    if acct is not None and (acct.holdings or acct.pending) \
            and not (bench.rebalance_monthly and new_month):
        return []
    reason = "buy" if acct is None or not acct.holdings else "rebalance"
    return [{"symbol": s, "weight": w, "reason": reason} for s, w in bench.weights.items()]


def _bar_rows(df: pd.DataFrame, since: date | None) -> list[list[Any]]:
    """Bars after ``since`` (or just the newest), each with the close before it."""
    prev = df["close"].shift(1)
    keep = df.index.date > since if since is not None else df.index == df.index[-1]
    return [[t.date().isoformat(), round(float(p), 6), round(float(o), 6), round(float(c), 6)]
            for t, p, o, c in zip(df.index[keep], prev[keep], df["open"][keep],
                                  df["close"][keep], strict=True)
            if not math.isnan(p)]


def _git_commit() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True,
                              text=True, encoding="utf-8", timeout=5, check=False,
                              cwd=Path(__file__).parent).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def record_day(engine: Engine, provider: Any, symbols: Sequence[str],
               candidates: Sequence[Candidate], benches: Sequence[Benchmark], *,
               calendar: MarketCalendar | None = None,
               now: datetime | None = None) -> RecordResult:
    """Write one row holding every arm, or nothing (:class:`NotRecordedError`)."""
    calendar = calendar or MarketCalendar()
    now = now or datetime.now(UTC)
    asof = completed_session(calendar, now)
    records = load_records(engine)
    if records and records[-1].asof >= asof:
        raise NotRecordedError(f"{asof} is already recorded")
    if now >= next_open(calendar, asof):
        raise NotRecordedError(f"too late for {asof}: the next session has opened")

    book = replay(records, calendar)
    # Where each engine arm's replay starts: the first record it appears in.
    starts = {c.name: next((r.asof for r in records if c.name in r.arms), asof)
              for c in candidates}
    first = datetime.combine(min([asof, *starts.values()]), datetime.min.time()) - LOOKBACK
    held = {s for a in book.accounts.values() for s in [*a.holdings, *a.pending]}
    wanted = set(symbols) | held | {s for b in benches for s in b.weights}
    bars = {s: fetch(provider, s, first, asof) for s in sorted(wanted)}

    arms: dict[str, dict[str, Any]] = {}
    for bench in benches:
        arms[bench.name] = {"kind": "benchmark", "cost_bps": bench.cost_bps,
                            "orders": _benchmark_orders(bench, book, asof)}
    for cand in candidates:
        acct = book.accounts.get(cand.name)
        # What the log says is held once yesterday's orders have filled.
        logged = {**acct.holdings, **acct.pending} if acct else {}
        logged = {s: v for s, v in logged.items() if v != 0}
        tape = {s: bars[s] for s in sorted(set(symbols) | set(logged))}
        sent, weights = engine_intents(cand, tape, starts[cand.name], asof)
        arms[cand.name] = {"kind": "engine", "cost_bps": COST_BPS, "config": cand.config_hash(),
                           "orders": _engine_orders(sent, weights, logged),
                           "engine_orders": sent}

    previous = records[-1].asof if records else None
    store = FundingStore(engine)
    store.audit("engine", ACTION, "ok", target=asof.isoformat(), arms=arms,
                bars={s: _bar_rows(df, previous) for s, df in bars.items()},
                source=getattr(provider, "name", type(provider).__name__),
                commit=_git_commit(), symbols=sorted(symbols))
    from trading_ai.storage.chain import verify_audit_log
    head = verify_audit_log(engine).head or ""
    return RecordResult(asof, {n: a["orders"] for n, a in arms.items()}, head)
