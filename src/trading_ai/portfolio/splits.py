"""
Stock splits.

After a 4-for-1 split the price is a quarter of what it was. A paper account
that still holds the old share count looks to have lost 75%, and saved
stop-losses sit far above the new price, so the engine would sell. This applies
each split once to the share count, the saved stops and targets, and the trade
ledger, before any new price is acted on.

On a real broker (Alpaca) the broker changes the share count itself; only our
stops and ledger are adjusted, and only once the broker shows the new count.
Until a known split is applied, the symbol's stops are on hold (they are in
the old prices) and an urgent alert says so. The same happens when the broker
restates a position like a split (share count up, average price down by the
same factor) before the free feed lists one.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
from loguru import logger

NEW_YORK = ZoneInfo("America/New_York")
LOOKBACK = timedelta(days=30)      # covers downtime without reaching into old history
RETRY = timedelta(minutes=10)      # after the split feed could not be read
# Yahoo can list a split late on the ex-date, so a "no split" answer is not
# kept for long, above all before the market has been open for a while.
RECHECK_EARLY = timedelta(minutes=5)
RECHECK = timedelta(hours=1)
SETTLED = time(10, 0)              # New York


@dataclass(frozen=True)
class Holding:
    symbol: str
    quantity: float
    opened: date | None
    price: float | None = None     # average entry price in our records


def checked_lately(last: datetime | None, now: datetime, wait: timedelta | None = None) -> bool:
    """
    Whether a feed answer from ``last`` still counts. One from an earlier day
    never does: today may be the ex-date.
    """
    if last is None:
        return False
    local = now.astimezone(NEW_YORK)
    if wait is None:
        wait = RECHECK_EARLY if local.time() < SETTLED else RECHECK
    return last.astimezone(NEW_YORK).date() == local.date() and now - last < wait


def list_holdings(broker: Any, recorder: Any) -> list[Holding]:
    """What is held and since when, from the trade ledger if there is one."""
    try:
        if recorder is not None:
            return [Holding(s, lot.quantity, lot.opened_at.date(), lot.avg_price)
                    for s, lot in recorder.open_lots().items()]
        return [Holding(p.symbol, p.quantity, p.opened_at.date() if p.opened_at else None)
                for p in broker.get_positions()]
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Could not list holdings: {exc}")
        return []


class SplitAdjuster:
    """
    Parameters
    ----------
    broker   : the paper broker, or a real one that adjusts itself
    exits    : the engine's ExitManager (saved stops and targets)
    recorder : TradeRecorder, or None for a throwaway paper run
    feed     : ``feed(symbol)`` → split ratios (4.0 = 4-for-1) indexed by ex-date
    alert    : ``alert(message, symbol, urgent)``; urgent while stops are on hold
    """

    def __init__(self, broker: Any, exits: Any, recorder: Any,
                 feed: Callable[[str], pd.Series],
                 alert: Callable[[str, str, bool], None] | None = None) -> None:
        self.broker = broker
        self.exits = exits
        self.recorder = recorder
        self.feed = feed
        self.alert = alert
        self._checked: dict[str, datetime] = {}
        self._warned: set[str] = set()
        self._on_hold: set[str] = set()
        self._unlisted: set[str] = set()      # restated by the broker, not by the feed
        self._failed: dict[str, datetime] = {}
        self._done: set[tuple[str, date]] = set()    # used when nothing is recorded

    def __call__(self, now: datetime) -> None:
        today = now.astimezone(NEW_YORK).date()
        holdings = self._holdings()
        # Sold in the meantime: a later purchase has levels in today's prices.
        for gone in self._on_hold - {h.symbol for h in holdings}:
            self._release(gone)
        for held in holdings:
            sym = held.symbol
            if "-" in sym or "/" in sym:
                continue
            # A broker that already shows a split is asked about again soon.
            if checked_lately(self._checked.get(sym), now,
                              RECHECK_EARLY if sym in self._unlisted else None):
                continue
            if sym in self._failed and now - self._failed[sym] < RETRY:
                continue
            try:
                series = self.feed(sym)
                waiting = False
                for stamp, ratio in sorted(series.items()):
                    ex = pd.Timestamp(stamp).date()
                    if (today - LOOKBACK <= ex <= today and math.isfinite(ratio)
                            and ratio > 0 and ratio != 1
                            and (held.opened is None or held.opened < ex)):
                        self._on_hold.add(sym)
                        self.exits.hold(sym)    # before anything can fail
                        applied = self._apply(held, ex, float(ratio))
                        if applied is None:
                            waiting = True
                            self._warn(sym, ratio, ex)
                            break
                        self._release(sym)
                        if applied:
                            held = Holding(sym, held.quantity * ratio, held.opened)
                if not waiting:
                    self._checked[sym] = now
                    self._failed.pop(sym, None)
                else:
                    self._failed[sym] = now
            except Exception as exc:  # noqa: BLE001 - never stop the trading cycle
                logger.warning(f"Splits: could not check {sym}: {exc}")
                self._failed[sym] = now
        self._watch_broker(today)

    def _release(self, sym: str) -> None:
        self._on_hold.discard(sym)
        self._warned.discard(sym)
        if sym not in self._unlisted:
            self.exits.release(sym)

    def _watch_broker(self, today: date) -> None:
        """A real broker may restate the shares before the feed lists the split."""
        if self.recorder is None or getattr(self.broker, "apply_split", None) is not None:
            return
        try:
            positions = {p.symbol: p for p in self.broker.get_positions()}
        except Exception as exc:  # noqa: BLE001 - keep whatever is on hold
            logger.warning(f"Splits: could not list positions: {exc}")
            return
        looks_split = set()
        for held in self._holdings():
            position = positions.get(held.symbol)
            if position is not None and _looks_split(held, position):
                looks_split.add(held.symbol)
                self.recorder.note_restatement(held.symbol, position.quantity / held.quantity)
            elif held.opened is not None and self.recorder.awaiting_split(
                    held.symbol, max(held.opened, today - LOOKBACK)):
                looks_split.add(held.symbol)    # part sold: the stop is still in old prices
            elif position is not None and math.isclose(
                    position.quantity, held.quantity, rel_tol=1e-3):
                # Any other count may be a sale not yet recorded: keep the note.
                self.recorder.note_restatement(held.symbol, None)
        for sym in self._unlisted - looks_split:
            self._unlisted.discard(sym)
            if sym not in self._on_hold:
                self.exits.release(sym)
        for sym in looks_split:
            self.exits.hold(sym)
            if sym in self._unlisted:
                continue
            self._unlisted.add(sym)
            message = (f"{sym} looks split at the broker but the split feed does not list it "
                       "yet. Its stop-loss is on hold: check the position")
            logger.warning(message)
            if self.alert is not None and sym not in self._warned:
                self.alert(message, sym, True)

    def _warn(self, sym: str, ratio: float, ex: date) -> None:
        if sym in self._warned:
            return
        self._warned.add(sym)
        message = (f"{sym} has a {ratio:g}-for-1 split on {ex} that the broker does not show "
                   "yet. Its stop-loss is on hold until it does: check the position")
        logger.warning(message)
        if self.alert is not None:
            self.alert(message, sym, True)

    def _holdings(self) -> list[Holding]:
        return list_holdings(self.broker, self.recorder)

    def _apply(self, held: Holding, ex: date, ratio: float) -> bool | None:
        """True = adjusted now, False = already done, None = broker not there yet."""
        sym = held.symbol
        if (sym, ex) in self._done:
            return False
        if self.recorder is not None and self.recorder.has_split(sym, ex):
            return False
        adjust = getattr(self.broker, "apply_split", None)
        # A sale may already have restated the lot: then only the stops are left.
        restated = (adjust is None and self.recorder is not None
                    and self.recorder.restated_since(sym, ex))
        if adjust is None and not restated:             # a real broker
            position = self.broker.get_position(sym)
            if position is not None and not math.isclose(
                    position.quantity, held.quantity * ratio, rel_tol=1e-3):
                return None
        # Recorded first: if this fails nothing has moved and it is retried.
        if self.recorder is not None:
            # Already in the ledger? Then 1-for-1, so it counts as done after a restart.
            self.recorder.record_split(sym, ex, 1.0 if restated else ratio)
        if adjust is not None:
            adjust(sym, ratio)
        self.exits.apply_split(sym, ratio)
        if self.recorder is not None:
            self.recorder.snapshot(self.broker)    # a restart restores from this
        self._done.add((sym, ex))
        message = f"{sym} split {ratio:g}-for-1 on {ex}: share count and stop-loss adjusted"
        logger.warning(message)
        if self.alert is not None:
            self.alert(message, sym, False)
        return True


def _looks_split(held: Holding, position: Any) -> bool:
    """Share count changed by a factor and average price by its inverse."""
    if position is None or not held.price or held.quantity <= 0:
        return False
    factor = position.quantity / held.quantity
    if not math.isfinite(factor) or factor <= 0 or abs(factor - 1) < 0.2:
        return False
    return math.isclose(position.avg_entry_price * factor, held.price, rel_tol=0.01)


def yfinance_splits(symbol: str) -> pd.Series:
    """Split history from Yahoo (free, no key)."""
    import yfinance as yf

    return yf.Ticker(symbol).splits
