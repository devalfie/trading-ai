"""
Long fault-injection run of the whole engine against a broker that outlives
the process, as Alpaca does. Not collected by pytest; run it directly:

    python -m tests.e2e.fault_sim --seeds 10 --cycles 800

One cycle is one hourly bar. Faults happen together and at random: orders
whose answer is lost, the process dying in the middle of an order, broker and
data outages, stock splits (listed late), market-wide crashes, the kill switch
and clock jumps. After every cycle the safety rules below must still hold.
"""

from __future__ import annotations

import argparse
import copy
import dataclasses
import logging
import random
import sys
import tempfile
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
from loguru import logger

from tests.e2e import harness
from tests.e2e.harness import PriceFeed, RandomGenerator, Stack, StackConfig, _FeedProvider
from trading_ai.brokers.paper import PaperBroker
from trading_ai.core.exceptions import BrokerConnectionError, OrderOutcomeUnknownError
from trading_ai.core.models import OrderSide, OrderStatus, TimeFrame
from trading_ai.portfolio.splits import NEW_YORK, SplitAdjuster
from trading_ai.runtime.service import ServiceConfig, TradingService

SYMBOLS = ["AAPL", "MSFT", "NVDA", "AMZN", "GOOG", "META", "TSLA", "AMD",
           "NFLX", "INTC", "CRM", "ORCL"]
CAPITAL = 100_000.0


class ProcessDied(BaseException):
    """The laptop lost power: nothing below may catch this."""


class Remote:
    """The broker's side. It survives restarts of our process."""

    def __init__(self, rng: random.Random) -> None:
        self.paper = PaperBroker(initial_capital=CAPITAL)
        self.paper.connect()
        self.rng = rng
        self.now = datetime(2026, 12, 1, tzinfo=UTC)
        self.down = False
        self.data_down = False
        self.p_lost_filled = self.p_lost_unsent = self.p_die = 0.0
        self.engine: Any = None
        self.violations: list[str] = []
        self.cycle = 0
        self.stats: Counter[str] = Counter()

    def flag(self, what: str) -> None:
        self.violations.append(f"cycle {self.cycle}: {what}")


class RemoteBroker:
    """What one process sees of ``Remote``: the same interface as AlpacaBroker."""

    def __init__(self, remote: Remote, **_: Any) -> None:
        self.r = remote
        self._unknown: dict[str, tuple[Any, bool]] = {}   # client id -> (order, sent)

    # things only the built-in paper account has must stay absent
    _HIDDEN = ("set_price", "apply_split", "restore_state", "pay_dividend")

    def connect(self) -> None: ...
    def disconnect(self) -> None: ...

    @property
    def is_connected(self) -> bool:
        return not self.r.down

    def restore_state(self, *_: Any) -> None:
        """The harness restores a paper book; a real account keeps its own."""

    def adjust_cash(self, amount: float) -> None:
        self._up()
        self.r.paper.adjust_cash(amount)

    def _up(self) -> None:
        if self.r.down:
            raise BrokerConnectionError("connection lost")

    def get_account(self) -> Any:
        self._up()
        return self.r.paper.get_account()

    def get_positions(self) -> list[Any]:
        self._up()
        return [copy.copy(p) for p in self.r.paper.get_positions()]

    def get_position(self, symbol: str) -> Any:
        self._up()
        return self.r.paper.get_position(symbol)

    def get_latest_price(self, symbol: str) -> float:
        self._up()
        return self.r.paper.get_latest_price(symbol)

    def get_latest_quotes(self, symbols: list[str]) -> dict[str, tuple[float, datetime]]:
        self._up()
        if self.r.data_down:
            raise ConnectionError("no data")
        return {s: (self.r.paper.get_latest_price(s), self.r.now) for s in symbols}

    def get_asset_info(self, symbol: str) -> Any:
        self._up()
        return self.r.paper.get_asset_info(symbol)

    def get_open_orders(self, symbol: str | None = None) -> list[Any]:
        self._up()
        return self.r.paper.get_open_orders(symbol)

    def get_order_status(self, order_id: str) -> Any:
        self._up()
        return self.r.paper.get_order_status(order_id)

    def get_recent_orders(self, after: Any = None) -> list[Any]:
        self._up()
        return list(self.r.paper._orders.values())

    def cancel_order(self, order_id: str) -> bool:
        self._up()
        return self.r.paper.cancel_order(order_id)

    def _fill(self, order: Any) -> Any:
        out = self.r.paper.submit_order(order)
        out.submitted_at = self.r.now
        out.filled_at = self.r.now          # the simulated clock, not today's
        return out

    def _check_buy(self, order: Any) -> None:
        r, engine = self.r, self.r.engine
        held = r.paper.get_position(order.symbol)
        if held is not None:
            r.flag(f"duplicate buy: {order.symbol} bought again while holding "
                   f"{held.quantity:g}")
        if engine.is_paused:
            r.flag(f"buy of {order.symbol} while paused ({engine.pause_reason})")
        acct = r.paper.get_account()
        price = r.paper.get_latest_price(order.symbol)
        cost = price * order.quantity
        exposure = sum(p.market_value for p in r.paper.get_positions())
        if cost > 0.075 * acct.equity * 1.02:
            r.flag(f"limit: {order.symbol} buy is {cost / acct.equity:.1%} of equity")
        if (exposure + cost) > 0.80 * acct.equity * 1.02:
            r.flag(f"limit: exposure {(exposure + cost) / acct.equity:.1%} after "
                   f"buying {order.symbol}")

    def submit_order(self, order: Any) -> Any:
        r = self.r
        self._up()
        if any(o.symbol == order.symbol for o, _ in self._unknown.values()):
            raise OrderOutcomeUnknownError(order.order_id, "earlier order unsettled")
        if order.side == OrderSide.BUY:
            self._check_buy(order)
        roll = r.rng.random()
        if roll < r.p_die:
            r.stats["died_in_order"] += 1
            if r.rng.random() < 0.5:
                self._fill(order)
            raise ProcessDied
        roll -= r.p_die
        if roll < r.p_lost_filled + r.p_lost_unsent:
            sent = roll < r.p_lost_filled
            r.stats["answer_lost_filled" if sent else "answer_lost_unsent"] += 1
            if sent:
                self._fill(order)
            else:
                order.status = OrderStatus.PENDING
            # The engine only sees a pending order until it asks again.
            pending = dataclasses.replace(order, status=OrderStatus.PENDING,
                                         filled_qty=0.0, filled_price=None)
            order.status = OrderStatus.PENDING
            self._unknown[order.client_id] = (pending if not sent else order, sent)
            raise OrderOutcomeUnknownError(order.order_id, "timed out")
        return self._fill(order)

    def settle_unknown(self) -> list[tuple[Any, bool]]:
        if self.r.down:
            return []
        out = []
        for key, (order, sent) in list(self._unknown.items()):
            if sent:
                order.status = OrderStatus.FILLED
            else:
                order.status = OrderStatus.REJECTED
            out.append((order, sent))
            del self._unknown[key]
        return out

    def close_position(self, symbol: str, notes: str = "") -> Any:
        self._up()
        pos = self.r.paper.get_position(symbol)
        if pos is None:
            return None
        from trading_ai.core.models import Order, OrderType
        order = Order(symbol=symbol, side=OrderSide.SELL, quantity=pos.quantity,
                      order_type=OrderType.MARKET, notes=notes)
        order.client_id = f"close-{symbol}-{self.r.rng.getrandbits(48):x}"
        return self.submit_order(order)

    def close_all_positions(self) -> list[Any]:
        closed = []
        for pos in self.get_positions():
            try:
                order = self.close_position(pos.symbol, notes="close_all")
            except Exception:       # noqa: BLE001 - as AlpacaBroker
                continue
            if order is not None:
                closed.append(order)
        return closed


class Data(_FeedProvider):
    def __init__(self, feed: PriceFeed, remote: Remote) -> None:
        super().__init__(feed)
        self.remote = remote

    def get_bars(self, *args: Any, **kw: Any) -> pd.DataFrame:
        if self.remote.data_down:
            raise ConnectionError("no data")
        return super().get_bars(*args, **kw)


class Run:
    def __init__(self, seed: int, verbose: bool = False) -> None:
        self.rng = random.Random(seed)
        self.remote = Remote(random.Random(seed + 1))
        self.feed = PriceFeed(SYMBOLS, seed=seed, bar_vol=0.006)
        self.splits: dict[str, list[tuple[datetime, float, int]]] = {}
        self.split_ratio: dict[str, float] = dict.fromkeys(SYMBOLS, 1.0)
        self.db = f"sqlite:///{Path(tempfile.mkdtemp(prefix='fault-')) / 'f.db'}"
        self.clock_skew = timedelta(0)
        self.split_due = False
        self.lease_time = 0.0
        self.alerts: list[tuple[int, str, str, str | None, str]] = []
        self.kills_open = 0
        self.streak: Counter[tuple[str, str]] = Counter()
        self.verbose = verbose
        self.stats = self.remote.stats
        self.remote.now = self._newest()
        for s in SYMBOLS:
            self.remote.paper.set_price(s, self.feed.last(s))
        self.stack = self.boot()

    def _newest(self) -> datetime:
        return max(df.index[-1] for df in self.feed.frames.values()).to_pydatetime()

    def _now(self) -> datetime:
        return self.remote.now + self.clock_skew

    def _split_feed(self, symbol: str) -> pd.Series:
        listed = {pd.Timestamp(when): ratio
                  for when, ratio, listed_at in self.splits.get(symbol, [])
                  if self.remote.cycle >= listed_at}
        return pd.Series(listed, dtype=float)

    def boot(self) -> Stack:
        remote = self.remote
        harness.PaperBroker = lambda **kw: RemoteBroker(remote, **kw)   # type: ignore
        cfg = StackConfig(symbols=SYMBOLS, capital=CAPITAL, paper_book="fault",
                          engine_clock=self._now, lease_clock=lambda: self.lease_time,
                          limits=harness.TradingLimits(max_orders_per_minute=10**6,
                                                       max_orders_per_day=10**6))
        rng = self.rng
        stack = Stack(self.db, cfg, generator_factory=lambda s: RandomGenerator(
            s, rng, p_signal=0.12))
        remote.engine = stack.engine
        record = stack.engine.activity.record

        def spy(kind: str, message: str, level: str = "info",
                symbol: str | None = None, **data: Any) -> Any:
            if level != "info":
                self.alerts.append((remote.cycle, kind, level, symbol, message))
            return record(kind, message, level=level, symbol=symbol, **data)

        stack.engine.activity.record = spy   # type: ignore[method-assign]

        def split_alert(message: str, sym: str, urgent: bool) -> None:
            spy("data_outage" if urgent else "split", message,
                level="critical" if urgent else "warning", symbol=sym)

        self.data = Data(self.feed, remote)
        service = TradingService(
            stack.engine, self.data,
            config=ServiceConfig(timeframe=TimeFrame.H1, fetch_deadline=None,
                                 closed_bars_only=False),
            symbols=SYMBOLS, recorder=stack.recorder, funding=stack.funding,
            lease=stack.lease, clock=self._now,
            adjustments=[SplitAdjuster(stack.broker, stack.engine.exits, stack.recorder,
                                       self._split_feed, alert=split_alert)])
        service._restore_stops()
        self.service = service
        return stack

    # ── faults ───────────────────────────────────────────────

    def restart(self, clean: bool) -> None:
        self.stats["clean_restart" if clean else "crash_restart"] += 1
        try:
            self.stack.stop() if clean else self.stack.crash()
        except Exception as exc:  # noqa: BLE001
            self.remote.flag(f"shutdown raised {type(exc).__name__}: {exc}")
        self.lease_time += 3600
        was_down = self.remote.down
        try:
            self.stack = self.boot()
        except Exception as exc:  # noqa: BLE001
            # main.run exits if the broker is down; the supervisor tries again.
            if not was_down:
                self.remote.flag(f"start failed: {type(exc).__name__}: {exc}")
            self.remote.down = False
            self.stack = self.boot()

    def start_split(self) -> None:
        today = self.remote.now.astimezone(NEW_YORK).date()
        if (self.remote.now - timedelta(hours=1)).astimezone(NEW_YORK).date() == today:
            self.split_due = True
            return
        self.split_due = False
        held = [p.symbol for p in self.remote.paper.get_positions()]
        sym = self.rng.choice(held or SYMBOLS)
        # US stocks only trade while the UTC and New York dates agree; these
        # round-the-clock bars don't, so skip a holding "opened" on the ex-date.
        lot = self.stack.recorder.open_lots().get(sym)
        if lot is not None and lot.opened_at.date() >= today:
            return
        if self.splits.get(sym):
            return
        ratio = self.rng.choice([2.0, 4.0, 10.0, 0.5])
        self.stats["split_held" if sym in held else "split_not_held"] += 1
        df = self.feed.frames[sym]
        for column in ("open", "high", "low", "close"):
            df[column] = df[column] / ratio
        self.remote.paper.apply_split(sym, ratio)
        lag = self.rng.choice([0, 0, 3, 30])
        self.splits[sym] = [(today, ratio, self.remote.cycle + lag)]

    def cycle(self, n: int) -> None:
        r, rng, remote = self, self.rng, self.remote
        remote.cycle = n
        engine = self.stack.engine

        if rng.random() < 0.01:
            remote.down = True
            r.stats["broker_outage"] += 1
        elif remote.down and rng.random() < 0.3:
            remote.down = False
        if rng.random() < 0.01:
            remote.data_down = True
            r.stats["data_outage"] += 1
        elif remote.data_down and rng.random() < 0.3:
            remote.data_down = False

        moves: dict[str, float] = {}
        if rng.random() < 0.006:
            r.stats["market_crash"] += 1
            moves = {s: -rng.uniform(0.04, 0.15) for s in SYMBOLS}
        elif rng.random() < 0.04:
            moves = {rng.choice(SYMBOLS): rng.choice([-1, 1]) * rng.uniform(0.03, 0.2)}
        bars = 1
        if rng.random() < 0.005:            # laptop asleep for days
            bars = rng.randint(24, 120)
            r.stats["sleep_gap"] += 1
        for _ in range(bars):
            self.feed.step(moves)
            moves = {}
        remote.now = self._newest()
        for s in SYMBOLS:
            remote.paper.set_price(s, self.feed.last(s))
        self.lease_time += 3600 * bars
        if rng.random() < 0.01:
            self.clock_skew = timedelta(hours=rng.choice([-26, -2, 2, 26, 200]))
            r.stats["clock_jump"] += 1
        elif self.clock_skew and rng.random() < 0.2:
            self.clock_skew = timedelta(0)

        if rng.random() < 0.008 or self.split_due:
            self.start_split()

        remote.p_lost_filled = remote.p_lost_unsent = 0.04
        remote.p_die = 0.01
        try:
            self.stack.lease.renew()
            self.service.run_cycle(symbols=SYMBOLS, now=remote.now)
            for _ in range(2):              # the 60 s sell-only checks
                remote.now += timedelta(seconds=60)
                self.service.check_exits_between_bars()
            self.operator(engine)
            self.check(engine)
        except ProcessDied:
            remote.down = False
            self.restart(clean=False)
            return
        except Exception as exc:  # noqa: BLE001
            remote.flag(f"cycle raised {type(exc).__name__}: {exc}")
        if rng.random() < 0.015:
            self.restart(clean=rng.random() < 0.5)

    def operator(self, engine: Any) -> None:
        if engine.is_paused:
            if self.rng.random() < 0.15 and not self.remote.down:
                self.stack.resume()
                self.stats["resume"] += 1
        elif self.rng.random() < 0.006:
            self.stats["kill"] += 1
            engine.kill("fault sim")

    # ── the rules ────────────────────────────────────────────

    def alerted(self, symbol: str, since: int = 10_000) -> bool:
        return any(a[3] == symbol or symbol in a[4] for a in self.alerts
                   if a[0] >= self.remote.cycle - since)

    def persist(self, kind: str, sym: str, bad: bool, after: int, what: str) -> None:
        if not bad:
            self.streak.pop((kind, sym), None)
            return
        self.streak[kind, sym] += 1
        if self.streak[kind, sym] == after:
            self.remote.flag(what)

    def check(self, engine: Any) -> None:
        remote = self.remote
        if remote.down:
            return
        held = {p.symbol: p for p in remote.paper.get_positions()}
        levels = engine.exits.all_levels()
        recorded = self.stack.recorder.expected_positions()
        for sym, pos in held.items():
            lv = levels.get(sym)
            stop = None if lv is None else lv["effective_stop"]
            self.persist("nostop", sym, stop is None and not self.alerted(sym), 2,
                         f"{sym} held ({pos.quantity:g}) with no stop and no alert")
            hold = engine.exits.on_hold(sym)
            self.persist("hold", sym, hold and not self.alerted(sym), 2,
                         f"{sym} stop on hold with no alert")
            self.persist("holdlong", sym, hold, 60, f"{sym} stop still on hold after 60 bars")
            price = remote.paper.get_latest_price(sym)
            self.persist("below", sym, stop is not None and not hold and not remote.data_down
                         and price < stop * 0.98, 3,
                         f"{sym} at {price:.2f}, below its stop {stop or 0:.2f}, still held")
            self.persist("farstop", sym, stop is not None and not hold
                         and not price * 0.3 < stop < price * 1.3, 2,
                         f"{sym} stop {stop or 0:.2f} is nowhere near price {price:.2f}")
        self.persist("kill", "", bool(held) and "KILL" in (engine.pause_reason or ""), 3,
                     f"still holding {', '.join(held)} after the kill switch")
        for sym in SYMBOLS:
            if sym not in held:
                for kind in ("nostop", "hold", "holdlong", "below", "farstop"):
                    self.streak.pop((kind, sym), None)
            have = held[sym].quantity if sym in held else 0.0
            want = recorded.get(sym, 0.0)
            if want < -1e-6:
                self.persist("short", sym, True, 1, f"{sym}: records show a short of {want:g}")
            # What an operator's Resume accepted as "the broker is right".
            want += self.stack.reconciler._baseline.get(sym, 0.0)
            self.persist("ledger", sym,
                         abs(have - want) > 1e-6 * max(1.0, have) and not engine.is_paused, 4,
                         f"{sym}: records say {want:g}, broker has {have:g}, not paused")
        floor = "below its high" in engine._risk._stop_reason
        self.persist("halt", "", engine.risk_halted and not engine.is_paused and not floor, 1,
                     f"new trades silently stopped: {engine._risk._stop_reason}")
        acct = remote.paper.get_account()
        if acct.cash < -1:
            remote.flag(f"cash is negative: {acct.cash:,.2f}")

    def run(self, cycles: int) -> None:
        for n in range(1, cycles + 1):
            try:
                self.cycle(n)
            except ProcessDied:
                self.remote.down = False
                self.restart(clean=False)
            except Exception as exc:  # noqa: BLE001
                self.remote.flag(f"harness: {type(exc).__name__}: {exc}")
                if self.verbose:
                    raise
            if len(self.remote.violations) >= 8:
                break


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--seeds", type=int, default=3)
    p.add_argument("--first-seed", type=int, default=1)
    p.add_argument("--cycles", type=int, default=400)
    p.add_argument("--verbose", action="store_true")
    args = p.parse_args()
    logger.remove()
    logging.disable(logging.CRITICAL)
    bad = 0
    for seed in range(args.first_seed, args.first_seed + args.seeds):
        run = Run(seed, args.verbose)
        run.run(args.cycles)
        fills = len(run.remote.paper.fills)
        print(f"seed {seed}: {run.remote.cycle} cycles, {fills} fills, "
              f"{dict(sorted(run.stats.items()))}")
        for v in run.remote.violations[:8]:
            print(f"   {v}")
        bad += bool(run.remote.violations)
    print(f"{bad} of {args.seeds} seeds broke a rule")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
