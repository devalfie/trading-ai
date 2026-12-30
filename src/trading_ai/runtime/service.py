"""
trading_ai.runtime.service
==========================
``TradingService``: the engine as a long-running, schedule-driven service.

It holds the body of the old ``trading-ai run`` loop, in the same order:

    heartbeat → for each due symbol: fetch bars (with a deadline) → paper price
    → ``engine.on_bar`` (= ``DecisionEngine.decide()`` + breaker, pre-trade gate
    and submission) → protective exits → recorder sync → funding refresh →
    transfer matcher (every ``match_every`` s) → reconcile → circuit breaker.

``run_cycle()`` is one pass and is what tests, the soak script and simulations
drive. ``run_forever()`` lets :class:`BarScheduler` decide when a pass is due,
keeps the heartbeat fresh while it waits (markets can be shut for days, and
``/healthz`` must not call that a hang), and does light housekeeping (history
sync, funding, reconciliation) while every market is closed.

Execution deliberately goes through ``engine.on_bar`` rather than acting on a
``Decision`` here: the breaker, pre-trade gate and trading-enabled switch live
there, so a caller can't skip them by accident (see ``DecisionEngine.decide``).

Nothing in this module prints; ``on_cycle`` gets a :class:`CycleReport` for
the CLI to show.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pandas as pd
from loguru import logger

from trading_ai.core.exceptions import BrokerConnectionError
from trading_ai.core.models import OrderSide, Signal, TimeFrame
from trading_ai.data.freshness import DaysWithout, missing_session
from trading_ai.engine.exits import CONFIRM_WINDOW, MAX_QUOTE_AGE, Quote
from trading_ai.runtime.bars import closed_bars
from trading_ai.runtime.calendar import MarketCalendar
from trading_ai.runtime.scheduler import BarScheduler, ScheduleConfig
from trading_ai.storage.integrity import running_problem

STOPS_BLIND_AFTER = timedelta(minutes=15)
"""Alert when a held symbol has had no fresh price for this long in market hours."""
_DAILY_RETRY = timedelta(seconds=60)
_FLATTEN_TRIES, _FLATTEN_WAIT = 5, 2.0     # extra passes when closing everything on exit

_INTRADAY_HISTORY = (TimeFrame.M1, TimeFrame.M5, TimeFrame.M15, TimeFrame.M30, TimeFrame.H1)
ENGINE_BARS = 400
"""Newest bars handed to the engine, on every timeframe: what replays are run with."""


@dataclass(frozen=True)
class ServiceConfig:
    timeframe: TimeFrame = TimeFrame.H1
    fetch_deadline: float | None = 30.0
    """Seconds to wait for one symbol's bars before giving up on it this cycle
    (None = wait forever, inline: used by deterministic tests)."""
    history_days: int | None = None
    """Calendar days requested per fetch. None: 600 days for daily bars (about
    enough for 12-month lookbacks), 100 for hourly and 60 for shorter bars, and
    only the newest :data:`ENGINE_BARS` are kept. A stock trades 7 hourly bars a
    session, so 60 days gave hourly only about 290."""
    max_bar_age: timedelta | None = None
    """Skip a symbol whose newest bar is older than this (None: 2 bars
    intraday, 4 days for daily bars, which covers long weekends)."""
    stale_guard: bool = True
    closed_bars_only: bool = True
    """Decide only on finished bars (see ``runtime.bars``). Replays turn this
    off: their newest bar is already complete."""
    heartbeat_max_age: float = 900.0
    """``/healthz`` fails when no heartbeat for this long."""
    max_sleep: float = 30.0
    """Longest single wait, so the heartbeat stays fresh and stop() is quick."""
    housekeeping_every: float = 300.0
    """While no symbol is due: history sync, funding, reconcile this often."""
    match_every: float = 600.0
    """Transfer auto-settle (Alpaca cash activity) at most this often."""
    max_consecutive_failures: int = 3
    """run_forever re-raises after this many failed cycles in a row, so the
    supervisor (systemd/Docker) restarts the process."""
    schedule: ScheduleConfig = field(default_factory=ScheduleConfig)

    def bar_history(self) -> timedelta:
        days = self.history_days
        if not days and self.timeframe is TimeFrame.H1:
            days = 100
        days = days or (60 if self.timeframe in _INTRADAY_HISTORY else 600)
        return timedelta(days=days)

    def bar_limit(self) -> int | None:
        """Newest bars to keep (None: all). Replays set ``history_days`` and are not cut."""
        return None if self.history_days else ENGINE_BARS

    def stale_after(self) -> timedelta:
        if self.max_bar_age is not None:
            return self.max_bar_age
        if self.timeframe.seconds >= TimeFrame.D1.seconds:
            return timedelta(days=4)
        return timedelta(seconds=2 * self.timeframe.seconds)


@dataclass
class SymbolResult:
    symbol: str
    status: str                  # signal | no signal | no data | stale | timeout | error
    signal: Signal | None = None
    detail: str | None = None
    fetch_failed: bool = False
    broker_failed: bool = False    # the broker couldn't be read, so nothing was decided

    @property
    def no_data(self) -> bool:
        return self.fetch_failed or self.status in ("no data", "stale", "timeout")


@dataclass
class CycleReport:
    started_at: datetime
    finished_at: datetime | None = None
    results: list[SymbolResult] = field(default_factory=list)
    exits: list[str] = field(default_factory=list)
    breaker: str | None = None

    @property
    def signals(self) -> list[Signal]:
        return [r.signal for r in self.results if r.signal is not None]

    @property
    def duration(self) -> float:
        end = self.finished_at or self.started_at
        return (end - self.started_at).total_seconds()


class TradingService:
    """
    Parameters
    ----------
    engine    : a wired DecisionEngine
    provider  : market data provider (``get_bars(symbol, tf, start=, end=)``)
    symbols   : symbols to trade (default: ``engine.symbols``)
    calendar  : market calendar (default: NYSE + 24/7 crypto)
    recorder  : TradeRecorder or None
    funding   : FundingService or None
    matcher   : ActivityMatcher or None
    lease     : EngineLease or None (released by :meth:`close`)
    on_cycle  : called with each CycleReport (the CLI prints it)
    accruals  : ``f(now)`` hooks that credit paper cash (T-bill sweep,
                dividends); run before each recorder sync
    adjustments : ``f(now)`` hooks that restate holdings (stock splits); run
                before any new price is used
    clock / monotonic / sleep : injectable for tests
    """

    def __init__(
        self,
        engine: Any,
        provider: Any,
        *,
        config: ServiceConfig | None = None,
        symbols: Sequence[str] | None = None,
        calendar: MarketCalendar | None = None,
        scheduler: BarScheduler | None = None,
        recorder: Any = None,
        funding: Any = None,
        matcher: Any = None,
        lease: Any = None,
        on_cycle: Callable[[CycleReport], None] | None = None,
        shadow: Any = None,
        accruals: Sequence[Callable[[datetime], Any]] = (),
        adjustments: Sequence[Callable[[datetime], Any]] = (),
        sleeve: Any = None,
        clock: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self.engine = engine
        self.provider = provider
        self.shadow = shadow     # mlops.shadow.ShadowRecorder: challengers on the same bars
        self.config = config or ServiceConfig()
        self.symbols = list(symbols if symbols is not None else engine.symbols)
        self.calendar = calendar or (scheduler.calendar if scheduler else MarketCalendar())
        self.scheduler = scheduler or BarScheduler(self.config.timeframe, self.calendar,
                                                   self.config.schedule)
        self.recorder = recorder
        self.funding = funding
        self.matcher = matcher
        self.lease = lease
        self.on_cycle = on_cycle
        self.accruals = tuple(accruals)
        self.adjustments = tuple(adjustments)
        self.sleeve = sleeve     # portfolio.sleeve.Sleeve: monthly fund mix, or None
        self._clock = clock or (lambda: datetime.now(UTC))
        self._monotonic = monotonic or time.monotonic
        self._stop = threading.Event()
        self._sleep = sleep or self._stop.wait
        self._next_match_at = 0.0
        self._started = False
        self._damaged = False        # the database file can't be trusted any more
        self.last_report: CycleReport | None = None
        self._cycles_without_data = 0
        self._days_without = DaysWithout()
        self._data_alerted = False
        self._quote_seen: dict[str, datetime] = {}     # last fresh price per held symbol
        self._quote_alerted: set[str] = set()
        self._stops_restored = False
        self._start_check_due = False
        self._last_mark: dict[str, Quote] = {}     # paper marks between bars

    # ── lifecycle ────────────────────────────────────────────

    def start(self) -> None:
        """Plan the first slot per symbol (``run_forever`` calls this)."""
        self.scheduler.start(self.symbols, self._now())
        self._started = True
        self.engine.heartbeat(max_age_seconds=self.config.heartbeat_max_age)
        for sym, at in sorted(self.scheduler.plan().items()):
            logger.info(f"Schedule: {sym} next at {at:%a %Y-%m-%d %H:%M:%S} UTC")
        self._restore_stops()
        self._start_check_due = True
        self._sell_what_fell_while_off(self._now())

    def _sell_what_fell_while_off(self, now: datetime) -> None:
        """
        Check stops before the first cycle can buy anything: a price may have
        passed one while nothing was running. (Loss limits are already checked
        before every order.) A holding whose market is shut is not sold on its
        old price: the check stays due, and the first cycle repeats it. Never
        raises; the cycle checks again.
        """
        if self.lease is not None and not self.lease.held:
            return
        waiting: list[str] = []

        def may_sell(symbol: str) -> bool:
            if self.calendar.is_open(symbol, now):
                return True
            waiting.append(symbol)
            return False

        try:
            self._adjust(now)   # a split while off: restate the stops first
            self.engine.check_exits(only=may_sell)
            self._start_check_due = bool(waiting)
            self.engine.sync_broker_stops()
            self._sync()   # on record now, even a stop whose reply was lost
        except Exception as exc:
            logger.warning(f"Start-up exit check failed: {exc}")

    def _restore_stops(self) -> None:
        """
        At start-up, and while a saved stop still waits for its position (an
        order that fills later), so it is watched before the next bar.
        """
        if self._stops_restored and not self.engine.exits.has_intents():
            return
        if self.lease is None or self.lease.held:
            self._stops_restored = self.engine.restore_stops()

    def stop(self) -> None:
        """Ask ``run_forever`` to return after the current step (thread-safe)."""
        self._stop.set()

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def close(self, flatten: bool = False) -> None:
        """
        Shut down. Positions stay open (with their saved stop/target levels)
        unless ``flatten``; then history is closed and the lease released.
        """
        if flatten:
            self.engine.emergency_stop("flatten on exit")
            for _ in range(_FLATTEN_TRIES):      # nothing retries once we have exited
                if not self.engine.flattening:
                    break
                self._sleep(_FLATTEN_WAIT)
                self.engine.retry_closes()
        if self.recorder is not None:
            try:
                self.recorder.stop(self.engine.broker)
            except Exception as exc:
                logger.error(f"Could not close trade history cleanly: {exc}")
        if self.lease is not None:
            self.lease.release()

    def run_forever(self) -> None:
        """Run scheduled cycles until :meth:`stop` (or KeyboardInterrupt).

        Between bars, stops and targets are checked every
        ``TRADING_EXIT_CHECK_SECONDS``; entries only happen in cycles."""
        if not self._started:
            self.start()
        failures = 0
        last_housekeeping = self._monotonic()
        exit_every = self.engine.exits.config.check_seconds
        last_exit_check = self._monotonic()
        while not self._stop.is_set():
            now = self._now()
            due = self.scheduler.due(now)
            if due:
                try:
                    report = self.run_cycle(due, now=now)
                    failures = 0
                except Exception as exc:
                    failures += 1
                    logger.exception(f"Cycle failed ({failures} in a row): {exc}")
                    self.engine.activity.record(
                        "cycle_error", f"Engine cycle failed: {exc}", level="error")
                    if failures >= self.config.max_consecutive_failures:
                        raise
                else:
                    self._retry_daily(report)
                    if self.on_cycle is not None:
                        self.on_cycle(report)
                last_housekeeping = last_exit_check = self._monotonic()
            elif self._monotonic() - last_housekeeping >= self.config.housekeeping_every:
                self.housekeeping()
                last_housekeeping = self._monotonic()
            self.engine.heartbeat(max_age_seconds=self.config.heartbeat_max_age)
            if self._stop.is_set():
                break
            self._retry_closes()
            if exit_every and self._monotonic() - last_exit_check >= exit_every:
                self.check_exits_between_bars()
                last_exit_check = self._monotonic()
            wait = self._wait_seconds(self._now())
            if exit_every:
                wait = min(wait, max(0.0, exit_every - (self._monotonic() - last_exit_check)))
            self._sleep(wait)

    def _wait_seconds(self, now: datetime) -> float:
        wake = self.scheduler.next_wakeup()
        wait = self.config.max_sleep if wake is None else (wake - now).total_seconds()
        return max(0.0, min(wait, self.config.max_sleep))

    # ── one pass ─────────────────────────────────────────────

    def run_cycle(self, symbols: Sequence[str] | None = None,
                  now: datetime | None = None) -> CycleReport:
        """
        One pass of the old loop body. ``symbols`` defaults to every symbol
        whose market is open at ``now``.
        """
        from trading_ai.observability import default_metrics, log_context, new_cycle_id
        with log_context(cycle_id=new_cycle_id()), default_metrics().time_cycle():
            return self._run_cycle(symbols, now)

    def _run_cycle(self, symbols: Sequence[str] | None, now: datetime | None) -> CycleReport:
        self.check_database()        # before any decision
        now = now or self._now()
        self.engine.heartbeat(max_age_seconds=self.config.heartbeat_max_age)
        if symbols is None:
            symbols = [s for s in self.symbols if self.calendar.is_open(s, now)]
        self._adjust(now)
        if self._start_check_due:
            self._sell_what_fell_while_off(now)
        report = CycleReport(started_at=now)
        for sym in symbols:
            report.results.append(self._process_symbol(sym, now))
        self._watch_data(report)

        self._retry_closes()
        report.exits = list(self.engine.check_exits())
        self._rebalance_sleeve(now)
        self.engine.sync_broker_stops()
        self._accrue(now)
        self._sync()
        report.breaker = self.engine.check_risk()
        if report.breaker:
            logger.warning(f"Circuit breaker tripped, trading paused: {report.breaker}")
        report.finished_at = self._now()
        self.last_report = report
        return report

    def _retry_closes(self) -> None:
        """Sales that failed are tried again, whatever the bar or exit-check timing."""
        if not self._may_sell():
            return
        try:
            self.engine.retry_closes()
        except Exception as exc:
            logger.error(f"Retrying failed closes went wrong: {exc}")

    def check_exits_between_bars(self) -> list[str]:
        """
        Sell-only pass over held positions that have saved stop/target levels and
        an open market, then the circuit breaker: on daily bars it would
        otherwise look at the account once a day. Makes no broker or data calls when there are none. Does
        nothing without the engine lease (but see :meth:`_may_sell`). Never raises.
        """
        try:
            if self.lease is not None and not self.lease.held:
                self.check_database()        # is that only because the file broke?
            if not self._may_sell():
                return []
            self.engine.settle_unknown()   # a late-found fill needs its stop now
            self._restore_stops()
            now = self._now()
            self._adjust(now)
            held = {s: lv for s, lv in self.engine.exits.all_levels().items()
                    if self.calendar.is_open(s, now)}
            symbols = sorted(s for s, lv in held.items() if not lv["broker_managed"])
            if not symbols:
                self._watch_quotes([], {}, now)    # market shut: yesterday's clock stops
                if held:                           # the broker holds these stops
                    self._check_breaker_now({})
                return []
            try:
                quotes = self._quotes(symbols)
            except Exception as exc:
                logger.warning(f"No prices for the between-bar exit check: {exc}")
                quotes = {}
            self._watch_quotes(symbols, quotes, self._now())
            closed = list(self.engine.check_exits_between_bars(quotes, self._now()))
            # Recorded at once, so a fill is matched even after a crash.
            placed = self.engine.sync_broker_stops()
            if closed or placed:
                self._sync()
            self._check_breaker_now(quotes)
            return closed
        except Exception as exc:
            logger.warning(f"Between-bar exit check failed: {exc}")
            return []

    def _check_breaker_now(self, quotes: dict[str, Quote]) -> None:
        """Run the account circuit breaker on current values. It only pauses."""
        try:
            self._mark_paper(quotes)
            self.engine.check_risk()
        except Exception as exc:
            logger.warning(f"Between-bar circuit breaker check failed: {exc}")

    def _mark_paper(self, quotes: dict[str, Quote]) -> None:
        """
        The built-in paper account only knows the prices it is told. Like the
        exits, take two successive fresh quotes: the one that hurts less is
        used, so a single bad print can't pause trading.
        """
        mark = getattr(self.engine.broker, "set_price", None)
        if mark is None or not quotes:
            return
        now = self._now()
        for pos in self.engine.broker.get_positions():
            quote = quotes.get(pos.symbol)
            if (quote is None or not quote.price > 0
                    or not -MAX_QUOTE_AGE <= now - quote.at <= MAX_QUOTE_AGE):
                continue
            last = self._last_mark.get(pos.symbol)
            self._last_mark[pos.symbol] = quote
            if last is None or not timedelta(0) < quote.at - last.at <= CONFIRM_WINDOW:
                continue
            kinder = max if pos.side == OrderSide.BUY else min
            mark(pos.symbol, kinder(quote.price, last.price))

    # ── blindness: no data must never be silent ──────────────

    def _watch_data(self, report: CycleReport) -> None:
        """Alert when cycle after cycle gets no usable prices at all."""
        for r in report.results:
            if self._days_without.due(r.symbol, r.no_data, report.started_at):
                self.engine.activity.record(
                    "data_outage", f"No usable price for {r.symbol} on {self._days_without.limit} "
                                   f"days in a row, so no decisions on it "
                                   f"({(r.detail or r.status)[:200]})",
                    level="critical", symbol=r.symbol)
        if not report.results:
            return
        if not all(r.no_data for r in report.results):
            self._cycles_without_data = 0
            if self._data_alerted:
                self._data_alerted = False
                self.engine.activity.record("data_outage", "Price data is back")
            return
        still_open = [s for s in self.symbols if self.calendar.is_open(s, report.started_at)]
        if len(report.results) < len(still_open):
            return      # a retry of a few symbols says nothing about the rest
        self._cycles_without_data += 1
        # Daily cycles retry every minute; intraday ones are a bar apart.
        daily = self.config.timeframe.seconds >= TimeFrame.D1.seconds
        if self._cycles_without_data >= (3 if daily else 2) and not self._data_alerted:
            self._data_alerted = True
            why = report.results[0].detail or report.results[0].status
            self.engine.activity.record(
                "data_outage", f"No usable price data for any symbol, so no trading decisions "
                               f"are being made ({why[:200]})", level="critical")

    def _watch_quotes(self, symbols: list[str], quotes: dict[str, Quote],
                      now: datetime) -> None:
        """Alert when a held position's stop can't be checked for lack of prices."""
        for sym in set(self._quote_seen) - set(symbols):     # sold, or market shut
            del self._quote_seen[sym]
            self._quote_alerted.discard(sym)
        for sym in symbols:
            quote = quotes.get(sym)
            if quote is not None and now - quote.at <= MAX_QUOTE_AGE:
                self._quote_seen[sym] = now
                self._quote_alerted.discard(sym)
            # Saved levels decide this, not the broker: during a broker outage
            # it can't say what is held, and that is when the alert matters.
            elif (now - self._quote_seen.setdefault(sym, now) >= STOPS_BLIND_AFTER
                  and sym not in self._quote_alerted):
                self._quote_alerted.add(sym)
                self.engine.activity.record(
                    "data_outage", f"No fresh price for {sym} for "
                                   f"{STOPS_BLIND_AFTER.seconds // 60} minutes: its stop-loss "
                                   f"is not being checked", level="critical", symbol=sym)

    def _retry_daily(self, report: CycleReport) -> None:
        """A daily symbol gets one slot a day, so try again while the market is open."""
        if self.config.timeframe.seconds < TimeFrame.D1.seconds:
            return
        at = self._now() + _DAILY_RETRY
        for r in report.results:
            if (r.no_data or r.broker_failed) and self.calendar.is_open(r.symbol, at):
                self.scheduler.retry(r.symbol, at)

    def _quotes(self, symbols: list[str]) -> dict[str, Quote]:
        """Fresh timestamped prices: the broker's last trades, else 1-minute bars."""
        live = getattr(self.engine.broker, "get_latest_quotes", None)
        if live is not None:
            return {s: Quote(price, at) for s, (price, at) in live(symbols).items()}
        end = self._now().astimezone(UTC).replace(tzinfo=None)
        out: dict[str, Quote] = {}
        deadline = time.monotonic() + (self.config.fetch_deadline or 30.0)

        def work() -> None:
            for sym in symbols:
                if time.monotonic() >= deadline:
                    return
                try:
                    df = self.provider.get_bars(sym, TimeFrame.M1,
                                                start=end - timedelta(minutes=15), end=end)
                    if df is None or df.empty:
                        continue
                    at = pd.Timestamp(df.index[-1])
                    at = at.tz_localize(UTC) if at.tzinfo is None else at.tz_convert(UTC)
                    out[sym] = Quote(float(df["close"].iloc[-1]), at.to_pydatetime())
                except Exception as exc:
                    logger.debug(f"{sym}: no 1-minute price for the exit check: {exc}")

        worker = threading.Thread(target=work, name="exit-quotes", daemon=True)
        worker.start()
        worker.join(max(0.0, deadline - time.monotonic()))
        return dict(out)

    def check_database(self) -> None:
        """
        Notice a database that broke while the engine was running, or a lost lease
        (it is never regained: only a restart helps). ``/healthz`` fails until that
        is over. Damage also pauses new orders, while stops keep being checked from
        memory. Never raises.
        """
        if self.recorder is None:
            return
        store = self.recorder.store
        found = running_problem(store.engine, store.url)
        problem, self._damaged = found or (None, False)
        if problem is None and self.lease is not None and not self.lease.held:
            problem = "this engine lost its lock on the account"
        before, self.engine.database_problem = self.engine.database_problem, problem
        watched, self.engine.stops_watched = self.engine.stops_watched, self._may_sell()
        if self._damaged and not self.engine.is_paused:     # again after a Resume, too
            self.engine.pause("the trading database is damaged")
        if problem and (not before or (watched and not self.engine.stops_watched)):
            logger.critical(f"The trading database can't be used: {problem}")
            if not self.engine.stops_watched:
                message = ("The engine lost its lock on the account, so it no longer checks "
                           "stops between price bars. It needs a restart.")
            elif self._damaged:
                message = ("The trading database is damaged, so new trades are paused. Stops "
                           "are still checked while the engine runs. Restore a backup before "
                           "restarting it.")
            else:
                message = "The trading database can't be reached; nothing is being saved."
            self.engine.activity.record("error", message, level="critical")
        elif before and not problem:
            logger.info("The trading database works again")

    def _may_sell(self) -> bool:
        """
        Whether this engine may act on stops between bars: it holds the lease, or lost it
        only because the file it lives in is damaged. No other engine can start on that
        file, so nobody else would watch them. An unreachable server is different:
        another engine may have taken over.
        """
        if self.lease is None or self.lease.held:
            return True
        return self._damaged and not self.lease.taken

    def housekeeping(self) -> None:
        """Book-keeping that is useful even while every market is shut."""
        self.check_database()
        self._accrue(self._now())
        try:
            self._sync()
        except Exception as exc:
            logger.warning(f"Housekeeping failed: {exc}")

    def _adjust(self, now: datetime) -> None:
        for hook in self.adjustments:
            try:
                hook(now)
            except Exception as exc:  # never stop trading
                logger.warning(f"Position adjustment failed: {exc}")

    def _rebalance_sleeve(self, now: datetime) -> None:
        if self.sleeve is None or (self.lease is not None and not self.lease.held):
            return

        def bars(symbol: str) -> pd.DataFrame:
            end = now.astimezone(UTC).replace(tzinfo=None)
            df = self.provider.get_bars(symbol, TimeFrame.D1,
                                        start=end - timedelta(days=90), end=end)
            return df[df.index.date < end.date()]      # finished days only

        try:
            self.sleeve.run(now, is_open=self.calendar.is_open, quotes=self._quotes, bars=bars)
        except Exception as exc:  # never stop trading
            logger.warning(f"Sleeve rebalance failed: {exc}")

    def _accrue(self, now: datetime) -> None:
        for hook in self.accruals:
            try:
                hook(now)
            except Exception as exc:  # income must never stop trading
                logger.warning(f"Paper cash accrual failed: {exc}")

    def _sync(self) -> None:
        if self.recorder is None or self._damaged:
            return
        broker = self.engine.broker
        self.recorder.sync(broker)
        if self.funding is not None:
            self.funding.refresh()
        if self.matcher is not None and self._monotonic() >= self._next_match_at:
            self.matcher.run_once()   # never raises
            self._next_match_at = self._monotonic() + self.config.match_every
        self.engine.reconcile()

    def _process_symbol(self, sym: str, now: datetime) -> SymbolResult:
        try:
            df, problem = self._fetch(sym, now)
        except Exception as exc:
            logger.warning(f"{sym}: {exc}")
            return SymbolResult(sym, "error", detail=str(exc), fetch_failed=True)
        try:
            if problem is not None:
                return problem
            assert df is not None
            broker = self.engine.broker
            if hasattr(broker, "set_price"):   # paper broker marks to the latest close
                broker.set_price(sym, float(df["close"].iloc[-1]))
            if self.config.closed_bars_only:   # after the mark: that wants the latest price
                df = closed_bars(df, sym, now, self.config.timeframe, self.calendar,
                                 self.scheduler.config.daily_before_close)
                if df.empty:
                    return SymbolResult(sym, "no data", detail="no finished bar yet")
                behind = self._behind(sym, df, now)
                if behind is not None:
                    return behind
            limit = self.config.bar_limit()
            if limit is not None:   # after dropping unfinished and extended-hours bars
                df = df.iloc[-limit:]
            signal = self.engine.on_bar(sym, df)
            if self.shadow is not None:
                self.shadow.observe(sym, df, signal)   # never raises, never trades
            return SymbolResult(sym, "signal" if signal else "no signal", signal)
        except BrokerConnectionError as exc:
            logger.warning(f"{sym}: {exc}")
            return SymbolResult(sym, "error", detail=str(exc), broker_failed=True)
        except Exception as exc:
            logger.warning(f"{sym}: {exc}")
            return SymbolResult(sym, "error", detail=str(exc))

    def _fetch(self, sym: str, now: datetime) -> tuple[pd.DataFrame | None, SymbolResult | None]:
        end = now.astimezone(UTC).replace(tzinfo=None)   # providers take naive UTC
        start = end - self.config.bar_history()
        tf = self.config.timeframe

        def get() -> pd.DataFrame:
            return self.provider.get_bars(sym, tf, start=start, end=end)

        deadline = self.config.fetch_deadline
        if deadline is None:
            df = get()
        else:
            box: dict[str, Any] = {}

            def work() -> None:
                try:
                    box["df"] = get()
                except BaseException as exc:   # surfaced below, in the cycle thread
                    box["err"] = exc

            worker = threading.Thread(target=work, name=f"bars-{sym}", daemon=True)
            worker.start()
            worker.join(deadline)
            if worker.is_alive():
                msg = f"{sym}: no market data within {deadline:g}s; skipped this cycle"
                logger.warning(msg)
                self.engine.activity.record("data_timeout", msg, level="warning", symbol=sym)
                return None, SymbolResult(sym, "timeout", detail=msg)
            if "err" in box:
                raise box["err"]
            df = box["df"]

        if df is None or df.empty:
            logger.warning(f"{sym}: no data")
            return None, SymbolResult(sym, "no data")
        stale = self._stale(df, now)
        if stale is not None:
            msg = f"{sym}: newest bar is {stale} old; skipped (stale data)"
            logger.warning(msg)
            self.engine.activity.record("stale_data", msg, level="warning", symbol=sym)
            return None, SymbolResult(sym, "stale", detail=msg)
        return df, None

    def _behind(self, sym: str, df: pd.DataFrame, now: datetime) -> SymbolResult | None:
        """Refuse to decide when the feed lacks the latest session's bar."""
        if not self.config.stale_guard:
            return None
        day = missing_session(df, sym, now, self.config.timeframe, self.calendar,
                              self.scheduler.config.daily_before_close)
        if day is None:
            return None
        msg = f"{sym}: no price for {day} from the data feed; skipped (stale data)"
        logger.warning(msg)
        self.engine.activity.record("stale_data", msg, level="warning", symbol=sym)
        return SymbolResult(sym, "stale", detail=msg)

    def _stale(self, df: pd.DataFrame, now: datetime) -> timedelta | None:
        if not self.config.stale_guard or not isinstance(df.index, pd.DatetimeIndex):
            return None
        last = df.index[-1]
        last = last.tz_localize(UTC) if last.tzinfo is None else last.tz_convert(UTC)
        age = now - last.to_pydatetime()
        return age if age > self.config.stale_after() else None

    def _now(self) -> datetime:
        now = self._clock()
        return now if now.tzinfo else now.replace(tzinfo=UTC)
