"""Write today's intended orders to the hash-chained audit log, before tomorrow opens.

Run once after the US close (and again if it fails): a day already recorded is
left alone, and a run after the next open writes nothing.

The engine arms have no saved state. Each day the live engine is replayed from
the arm's first record to today's close, and the orders it sends on today's bar
are the intents. If the replay and the logged account disagree about what is
held (revised prices, a config change), a ``reconcile`` order closes the gap.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import threading
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
from loguru import logger
from sqlalchemy.engine import Engine

from trading_ai.core.models import TimeFrame
from trading_ai.data import fx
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
from trading_ai.research.forward.arms import (
    COST_BPS,
    SCAN,
    SEED,
    SPREAD,
    VIX,
    VIX_DAYS,
    WIDE,
    WIDE_CALM,
    Benchmark,
    TrendRule,
)
from trading_ai.research.forward.book import ACTION, Book, DayRecord, next_open, replay
from trading_ai.runtime.calendar import MarketCalendar
from trading_ai.sim import FixedSlippage, SimRunner
from trading_ai.universe import load_shortlist

SETTLE = timedelta(minutes=30)        # after the close, for the day's bar to be final
LOOKBACK = timedelta(days=900)        # calendar days of history before the first record
SCAN_WAIT = timedelta(hours=3)        # after the close, how long to wait for the market scan
FX = fx.SYMBOL
TRIAL_ACTION = "forward.trial"    # trials are their own rows, written after the day's
SPREAD_LIMIT, WIDE_LIMIT = 300.0, 900.0      # seconds each trial may take
VIX_SETTLE = timedelta(hours=1)     # the VIX closes 15 minutes after the stock market


UK_BANK_RATE_PERCENT = 4.0       # held at 4% on 17 Dec 2026


class NotRecordedError(RuntimeError):
    """Nothing was written; the message says why."""


@dataclass(frozen=True)
class RecordResult:
    asof: date
    orders: dict[str, list[dict[str, Any]]]
    head: str                          # newest audit hash: keep a copy somewhere else
    trials: dict[str, dict[str, Any]] = field(default_factory=dict)
    lost: tuple[date, ...] = ()        # sessions since the last record that have none


def completed_session(calendar: MarketCalendar, now: datetime) -> date:
    for back in range(14):
        at = now - timedelta(days=back)
        session = calendar.session_at(at)
        if session is not None and session.close + SETTLE <= now:
            return session.close.date()
    raise NotRecordedError("no finished NYSE session in the last 14 days")


def read_shortlist(root: Path, calendar: MarketCalendar, now: datetime) -> list[str]:
    """Today's market-scan picks. If the scan is in use but not done yet, ask to
    be run again, for a few hours: after that the day is recorded without it."""
    picks = load_shortlist(root, now, calendar)
    latest = root / "shortlist" / "latest.json"
    if picks or not latest.exists():
        return picks
    asof = completed_session(calendar, now)
    session = calendar.session_at(datetime.combine(asof, datetime.min.time(), tzinfo=UTC)
                                  + timedelta(hours=17))
    try:
        doc = json.loads(latest.read_text(encoding="utf-8"))
        done = doc.get("session") == asof.isoformat() and doc.get("status") == "ok"
    except (OSError, ValueError, AttributeError):
        done = False
    if not done and session is not None and now < session.close + SCAN_WAIT:
        raise NotRecordedError(f"waiting for the market scan of {asof}")
    return picks


def load_records(engine: Engine) -> list[DayRecord]:
    """The recorded days, each with its trials. A trial is taken from its first
    good row for that day."""
    store = FundingStore(engine)
    entries = store.audit_entries(limit=100_000, action_prefix=ACTION)
    trials: dict[str, dict[str, Any]] = {}
    for e in reversed(store.audit_entries(limit=100_000, action_prefix=TRIAL_ACTION)):
        if e["result"] == "ok":
            day = trials.setdefault(e["target"], {})
            for name, entry in e["detail"]["trials"].items():
                day.setdefault(name, entry)
    records = [DayRecord.from_entry(e) for e in reversed(entries)]
    return [replace(r, trials={**trials.get(r.asof.isoformat(), {}), **r.trials})
            for r in records]


def _within(seconds: float, work: Callable[[], Any]) -> Any:
    """``work()``, given up on after ``seconds``. A hung thread cannot be killed,
    so it is left behind; it writes nothing and ends with the process."""
    done: list[Any] = []
    failed: list[BaseException] = []

    def run() -> None:
        try:
            done.append(work())
        except BaseException as exc:  # handed to the caller
            failed.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    if thread.is_alive():
        raise NotRecordedError(f"gave up after {seconds:g} seconds")
    if failed:
        raise failed[0]
    return done[0]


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


class _Gated:
    """A signal generator that only speaks for names that may be opened that day,
    or are already held."""

    def __init__(self, symbol: str, inner: Any, allowed: dict[date, set[str]],
                 broker: Any) -> None:
        self.symbol, self.inner, self.allowed, self.broker = symbol, inner, allowed, broker

    def generate(self, df_primary: pd.DataFrame, **kwargs: Any) -> Any:
        day = df_primary.index[-1].date()
        if self.symbol in self.allowed.get(day, ()) or self.broker.get_position(self.symbol):
            return self.inner.generate(df_primary=df_primary, **kwargs)
        return None


def engine_intents(candidate: Candidate, tape: dict[str, pd.DataFrame], start: date,
                   asof: date, allowed: dict[date, set[str]] | None = None,
                   ) -> tuple[list[dict[str, Any]], dict[str, float], pd.Series]:
    """Orders the engine sends on the ``asof`` bar, its positions afterwards as
    shares of equity, and the replay's equity by day."""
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
        engine = engine_factory(list(tape), candidate.resolved_strategies())(broker, clock)
        if allowed is not None:
            gens = engine._generators
            for sym in list(gens):
                gens[sym] = _Gated(sym, gens[sym], allowed, broker)
        return engine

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
    curve = result.equity.astype(float)
    curve.index = pd.DatetimeIndex(curve.index).date
    return sent, weights, curve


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


def _trend_orders(rule: TrendRule, book: Book,
                  bars: dict[str, pd.DataFrame]) -> list[dict[str, Any]]:
    close = bars[rule.index]["close"]
    if len(close) < rule.days:
        raise NotRecordedError(f"only {len(close)} bars for the {rule.days}-day rule")
    want = rule.index if close.iloc[-1] > close.iloc[-rule.days:].mean() else rule.cash
    acct = book.accounts.get(rule.name)
    held = {**acct.holdings, **acct.pending} if acct else {}
    if held.get(want, 0.0) > 0:
        return []
    other = rule.cash if want == rule.index else rule.index
    return [{"symbol": other, "weight": 0.0, "reason": "switch"},
            {"symbol": want, "weight": 1.0, "reason": "switch"}]


def _open_symbols(book: Book, names: Iterable[str]) -> set[str]:
    """Symbols the given accounts hold, or have an order in for. A pending sell
    still needs a bar to fill on, so it counts."""
    out: set[str] = set()
    for name in names:
        acct = book.accounts.get(name)
        if acct:
            out |= {s for held in (acct.holdings, acct.pending)
                    for s, v in held.items() if v != 0}
    return out


def _fetch_some(provider: Any, symbols: Iterable[str], start: datetime,
                asof: date) -> dict[str, pd.DataFrame]:
    """Like :func:`fetch`, but a symbol without prices is left out, not fatal."""
    out = {}
    for sym in sorted(set(symbols)):
        try:
            out[sym] = fetch(provider, sym, start, asof)
        except NotRecordedError as exc:
            logger.warning(f"Forward record: left out {sym}: {exc}")
    return out


def pounds_rate(provider: Any, asof: date) -> float | None:
    """Dollars per pound at ``asof``'s close, or None: the row is written without it."""
    rate = fx.daily_rate(provider, asof)
    if rate is None:
        logger.warning(f"Forward record: no pound rate for {asof}")
        return None
    return rate.dollars_per_pound


def uk_bank_rate() -> float:
    """Bank Rate as a fraction a year, from ``TRADING_UK_BANK_RATE`` (per cent)."""
    raw = os.environ.get("TRADING_UK_BANK_RATE", "").strip()
    try:
        percent = float(raw) if raw else UK_BANK_RATE_PERCENT
    except ValueError:
        percent = UK_BANK_RATE_PERCENT
    return (percent if 0 <= percent <= 25 else UK_BANK_RATE_PERCENT) / 100


def _bar_rows(df: pd.DataFrame, since: date | None,
              last: date | None = None) -> list[list[Any]]:
    """Bars after ``since`` (or just the newest), each with the close before it.

    ``last`` is the symbol's newest stored bar. If it is older than ``since``
    (a day's fetch failed), the first row spans the gap: its previous close is
    the close of ``last``, so the missed move still counts."""
    prev = df["close"].shift(1)
    if since is not None and last is not None and last < since:
        known = df["close"][df.index.date <= last]
        new = df.index[df.index.date > since]
        if len(known) and len(new):
            prev.loc[new[0]] = known.iloc[-1]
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


def _trial_tape(provider: Any, symbols: Sequence[str], name: str,
                records: Sequence[DayRecord],
                asof: date) -> tuple[date, datetime, dict[str, pd.DataFrame]]:
    """A trial's first recorded day, and the bars its replay needs."""
    start = next((r.asof for r in records if name in r.trials), asof)
    first = datetime.combine(start, datetime.min.time()) - LOOKBACK
    return start, first, {s: fetch(provider, s, first, asof) for s in sorted(symbols)}


def trial_entry(candidate: Candidate, tape: dict[str, pd.DataFrame], start: date,
                name: str, records: Sequence[DayRecord], asof: date,
                allowed: dict[date, set[str]] | None = None) -> dict[str, Any]:
    """One day of a list on trial: what it holds and how it has done. Only shares of
    equity are kept, never prices, because the record may be published.

    ``day`` is the return since the list's previous record, both ends taken from the
    same replay, and ``total`` compounds those, so a later change to the code or to
    adjusted prices cannot rewrite days already recorded."""
    mine = [r for r in records if name in r.trials]
    sent, weights, curve = engine_intents(candidate, tape, start, asof, allowed)
    day = float(curve[asof] / curve[mine[-1].asof] - 1) if mine else 0.0
    total = (1 + (mine[-1].trials[name]["total"] if mine else 0.0)) * (1 + day) - 1
    return {"since": start.isoformat(), "day": round(day, 8), "total": round(total, 8),
            "symbols": sorted(tape), "config": candidate.config_hash(),
            "weights": {s: round(w, 6) for s, w in sorted(weights.items())},
            "sent": [{k: o[k] for k in ("symbol", "side", "status")} for o in sent]}


def calm_days(vix: pd.DataFrame, tape: dict[str, pd.DataFrame]) -> dict[date, bool]:
    """For each day of ``tape``: did the VIX close below its own average of the
    last ``VIX_DAYS`` closes, that day included? A day without a VIX bar takes
    the last reading before it."""
    close = vix["close"]
    calm = close < close.rolling(VIX_DAYS).mean()
    calm.index = pd.DatetimeIndex(calm.index).date
    days = sorted({t.date() for df in tape.values() for t in df.index})
    flags = calm.reindex(sorted(set(calm.index) | set(days))).ffill()
    return {d: bool(flags[d] == 1) for d in days}


def wide_pair(candidate: Candidate, provider: Any, symbols: Sequence[str],
              records: Sequence[DayRecord], asof: date) -> dict[str, dict[str, Any]]:
    """The wide list as the engine trades it, and buying only on calm days. Both
    come from the same bars and are written together or not at all, so their
    days stay paired. Only the yes/no of the VIX reading is kept."""
    start, first, tape = _trial_tape(provider, symbols, WIDE, records, asof)
    vix = fetch(provider, VIX, first, asof)        # refuses a missing or stale reading
    if len(vix) < VIX_DAYS:
        raise NotRecordedError(f"only {len(vix)} VIX closes, the rule needs {VIX_DAYS}")
    calm = calm_days(vix, tape)
    allowed = {d: set(tape) if ok else set() for d, ok in calm.items()}
    out = {WIDE: trial_entry(candidate, tape, start, WIDE, records, asof),
           WIDE_CALM: trial_entry(candidate, tape, start, WIDE_CALM, records, asof, allowed)}
    out[WIDE_CALM]["calm"] = calm[asof]
    return out


def record_trials(engine: Engine, provider: Any, champion: Candidate,
                  records: Sequence[DayRecord], asof: date, *, spread: Sequence[str],
                  wide: Sequence[str], calendar: MarketCalendar,
                  now: datetime) -> dict[str, dict[str, Any]]:
    """Add the trials a recorded day still lacks, each as its own row and under
    its own time limit. A failure is logged as a row too, so the gap is on the
    record, and a later try before the next open fills it."""
    before = [r for r in records if r.asof < asof]
    have = {name for r in records if r.asof == asof for name in r.trials}

    def spread_trial() -> dict[str, dict[str, Any]]:
        start, _, tape = _trial_tape(provider, spread, SPREAD, before, asof)
        return {SPREAD: trial_entry(champion, tape, start, SPREAD, before, asof)}

    def pair() -> dict[str, dict[str, Any]]:
        session = calendar.session_on(asof)
        if session is None or now < session.close + VIX_SETTLE:
            raise NotRecordedError("the VIX has not had an hour to settle")
        return wide_pair(champion, provider, wide, before, asof)

    store = FundingStore(engine)
    out: dict[str, dict[str, Any]] = {}
    for name, wanted, limit, work in ((SPREAD, spread, SPREAD_LIMIT, spread_trial),
                                      (WIDE, wide, WIDE_LIMIT, pair)):
        if not wanted or name in have:
            continue
        try:
            entries = _within(limit, work)
            store.audit("engine", TRIAL_ACTION, "ok", target=asof.isoformat(), trials=entries)
            out |= entries
        except Exception as exc:  # noqa: BLE001 - a trial must not lose the day
            logger.warning(f"Forward record: no {name} trial for {asof}: {exc}")
            store.audit("engine", TRIAL_ACTION, "failed", target=asof.isoformat(),
                        trial=name, error=str(exc)[:300])
    return out


def record_day(engine: Engine, provider: Any, symbols: Sequence[str],
               candidates: Sequence[Candidate], benches: Sequence[Benchmark], *,
               trend: TrendRule | None = None, shortlist: Sequence[str] = (),
               pool: Sequence[str] = (), spread: Sequence[str] = (),
               wide: Sequence[str] = (),
               calendar: MarketCalendar | None = None,
               now: datetime | None = None) -> RecordResult:
    """Write one row holding every arm, or nothing (:class:`NotRecordedError`).

    ``shortlist`` adds the ``scan`` arm and ``pool`` feeds the random-pick
    control; ``spread`` follows a trial list and ``wide`` a pair of them, with and
    without the VIX rule. Trials run after the row is saved (:func:`record_trials`),
    so none of this can stop it being written."""
    calendar = calendar or MarketCalendar()
    now = now or datetime.now(UTC)
    asof = completed_session(calendar, now)
    records = load_records(engine)
    champion = next((c for c in candidates if c.name == "champion"), None)
    if records and records[-1].asof >= asof:
        added: dict[str, Any] = {}
        if champion is not None and records[-1].asof == asof and now < next_open(calendar, asof):
            added = record_trials(engine, provider, champion, records, asof, spread=spread,
                                  wide=wide, calendar=calendar, now=now)
        raise NotRecordedError(f"{asof} is already recorded"
                               + (f"; added {', '.join(added)}" if added else ""))
    if now >= next_open(calendar, asof):
        raise NotRecordedError(f"too late for {asof}: the next session has opened, "
                               "so this day is lost")

    book = replay(records, calendar)
    # Where each engine arm's replay starts: the first record it appears in.
    starts = {name: next((r.asof for r in records if name in r.arms), asof)
              for name in [*(c.name for c in candidates), SCAN]}
    first = datetime.combine(min([asof, *starts.values()]), datetime.min.time()) - LOOKBACK
    wanted = set(symbols) | _open_symbols(book, [n for n in book.accounts if n != SCAN])
    wanted |= {s for b in benches for s in b.weights}
    if trend is not None:
        wanted |= {trend.index, trend.cash}
    bars = {s: fetch(provider, s, first, asof) for s in sorted(wanted)}

    arms: dict[str, dict[str, Any]] = {}
    for bench in benches:
        arms[bench.name] = {"kind": "benchmark", "cost_bps": bench.cost_bps,
                            "orders": _benchmark_orders(bench, book, asof)}
    if trend is not None:
        arms[trend.name] = {"kind": "benchmark", "cost_bps": trend.cost_bps,
                            "orders": _trend_orders(trend, book, bars)}

    def engine_arm(name: str, cand: Candidate, tape: dict[str, pd.DataFrame],
                   allowed: dict[date, set[str]] | None = None) -> None:
        acct = book.accounts.get(name)
        # What the log says is held once yesterday's orders have filled.
        logged = {**acct.holdings, **acct.pending} if acct else {}
        logged = {s: v for s, v in logged.items() if v != 0}
        sent, weights, _ = engine_intents(cand, tape, starts[name], asof, allowed)
        arms[name] = {"kind": "engine", "cost_bps": COST_BPS, "config": cand.config_hash(),
                      "orders": _engine_orders(sent, weights, logged), "engine_orders": sent}

    for cand in candidates:
        held = _open_symbols(book, [cand.name])
        engine_arm(cand.name, cand, {s: bars[s] for s in sorted(set(symbols) | held)})

    scan_held = _open_symbols(book, [SCAN])
    past = {r.asof: set(r.shortlist) for r in records if r.asof >= starts[SCAN]}
    listed = set(shortlist).union(*past.values()) if shortlist or scan_held else set()
    extra = _fetch_some(provider, (listed | scan_held | set(pool)) - set(bars), first, asof)
    every = {**extra, **bars}
    picks = [s for s in shortlist if s in every]
    if champion is not None and (picks or scan_held):
        try:
            if scan_held - set(every):
                raise NotRecordedError(f"no price for held {sorted(scan_held - set(every))}")
            tape = {s: every[s] for s in sorted((listed | scan_held) & set(every))}
            engine_arm(SCAN, champion, tape, {**past, asof: set(picks)})
        except Exception as exc:  # noqa: BLE001 - a log-only arm must not lose the day
            logger.warning(f"Forward record: no scan arm for {asof}: {exc}")

    # Only what is needed to score: the replay's other names stay out of the row.
    keep = set(bars) | ((set(pool) | scan_held) & set(every))
    previous = records[-1].asof if records else None
    stored = {s: date.fromisoformat(rows[-1][0])
              for r in records for s, rows in r.bars.items() if rows}
    store = FundingStore(engine)
    store.audit("engine", ACTION, "ok", target=asof.isoformat(), arms=arms,
                bars={s: _bar_rows(every[s], previous, stored.get(s)) for s in sorted(keep)},
                source=getattr(provider, "name", type(provider).__name__),
                commit=_git_commit(), symbols=sorted(symbols), shortlist=picks,
                pool=sorted(set(pool) & set(every)), seed=SEED,
                gbpusd=pounds_rate(provider, asof), uk_rate=uk_bank_rate())
    lost: tuple[date, ...] = ()
    if previous is not None:
        between = (previous + timedelta(days=n) for n in range(1, (asof - previous).days))
        lost = tuple(d for d in between if calendar.session_on(d) is not None)
    trials: dict[str, dict[str, Any]] = {}
    if champion is not None:
        trials = record_trials(engine, provider, champion, load_records(engine), asof,
                               spread=spread, wide=wide, calendar=calendar, now=now)
    from trading_ai.storage.chain import verify_audit_log
    head = verify_audit_log(engine).head or ""
    return RecordResult(asof, {n: a["orders"] for n, a in arms.items()}, head, trials,
                        lost)
