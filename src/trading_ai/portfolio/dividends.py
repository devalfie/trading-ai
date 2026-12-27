"""
Dividends on what is held.

:class:`DividendPayer` pays them into the paper account. Call ``run`` once a day
with a feed of ``{ex_date: per_share}`` per symbol. Each dividend is paid once,
also across restarts.

:class:`DividendStops` lowers saved stops and targets by the dividend on the
ex-date, on any broker. The engine reads price history that is restated for
each dividend, but its saved stops are in the prices of the day they were set.
Left alone, a large dividend looks like a fall and sells the holding (Microsoft
fell 10% on 15 Nov 2004 only because it paid $3 a share).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
from loguru import logger

from trading_ai.brokers.paper import PaperBroker
from trading_ai.portfolio.splits import NEW_YORK, RETRY, checked_lately, list_holdings

LOOKBACK = timedelta(days=30)   # covers downtime without reaching into old history


class DividendPayer:
    """
    Parameters
    ----------
    broker     : the paper broker
    feed       : ``feed(symbol)`` → dividends per share, indexed by ex-date
    state_path : JSON list of dividends already paid
    """

    def __init__(self, broker: PaperBroker, feed: Callable[[str], pd.Series],
                 state_path: Path | None = None) -> None:
        self.broker = broker
        self.feed = feed
        self.state_path = state_path
        self._paid: set[str] = set()
        if state_path is not None and state_path.exists():
            try:
                self._paid = set(json.loads(state_path.read_text(encoding="utf-8")))
            except (OSError, ValueError, TypeError) as exc:
                logger.warning(f"Dividends: unreadable state, starting fresh: {exc}")

    def run(self, today: date) -> float:
        """Pay anything that went ex in the last 30 days and is still owed."""
        total = 0.0
        for pos in self.broker.get_positions():
            try:
                series = self.feed(pos.symbol)
            except Exception as exc:  # noqa: BLE001 - try again tomorrow
                logger.warning(f"Dividends: no data for {pos.symbol}: {exc}")
                continue
            for stamp, per_share in series.items():
                ex = pd.Timestamp(stamp).date()
                key = f"{pos.symbol}:{ex.isoformat()}"
                if key in self._paid or not today - LOOKBACK <= ex <= today:
                    continue
                amount = self.broker.pay_dividend(pos.symbol, float(per_share), ex)
                if amount:
                    total += amount
                    self._paid.add(key)
                    self._save()
        return total

    def _save(self) -> None:
        if self.state_path is None:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(sorted(self._paid)), encoding="utf-8")
            tmp.replace(self.state_path)
        except OSError as exc:
            logger.warning(f"Dividends: could not save state: {exc}")


class DividendStops:
    """
    Parameters
    ----------
    broker   : any broker, asked what is held when there is no recorder
    exits    : the engine's ExitManager (saved stops and targets)
    recorder : TradeRecorder, or None for a throwaway paper run
    feed     : ``feed(symbol)`` → dividends per share, indexed by ex-date
    alert    : ``alert(message, symbol, urgent)``, for an amount it won't apply

    Run it after the split adjuster: the feed's amounts are per share of today.
    Until the feed lists a dividend, or if it can't be read, stops stay where
    they are, so a holding may be sold too early, and a short (off
    by default) bought back too late. A level set on or after the
    ex-date is already in the new prices and is left alone.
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
        self._failed: dict[str, datetime] = {}
        self._refused: set[tuple[str, date]] = set()

    def __call__(self, now: datetime) -> None:
        for held in list_holdings(self.broker, self.recorder):
            sym = held.symbol
            levels = self.exits.levels(sym)
            if (held.opened is None or "-" in sym or "/" in sym or levels is None
                    or levels.broker_managed or self.exits.on_hold(sym)
                    or checked_lately(self._checked.get(sym), now)
                    or checked_lately(self._failed.get(sym), now, RETRY)):
                continue
            try:
                self._apply(sym, held.opened, self.feed(sym), now.astimezone(NEW_YORK).date())
                self._checked[sym] = now
            except Exception as exc:  # noqa: BLE001 - never stop the trading cycle
                logger.warning(f"Dividends: could not check {sym}: {exc}")
                self._failed[sym] = now

    def _apply(self, sym: str, opened: date, series: pd.Series, today: date) -> None:
        for stamp, per_share in sorted(series.items()):
            ex = pd.Timestamp(stamp).date()
            if not (today - LOOKBACK <= ex <= today and opened < ex) or per_share == 0:
                continue
            try:
                if self.exits.apply_dividend(sym, float(per_share), ex):
                    logger.info(f"{sym} paid a dividend of {per_share:g} a share (ex {ex}): "
                                "stop-loss and target lowered by it")
            except ValueError as exc:
                if (sym, ex) in self._refused:
                    continue
                self._refused.add((sym, ex))
                message = (f"{sym} stop-loss left as it was on {ex}: {exc}. "
                           "It may act at the wrong price: check the position")
                logger.warning(message)
                if self.alert is not None:
                    self.alert(message, sym, True)


def yfinance_dividends(symbol: str) -> pd.Series:
    """Dividend history from Yahoo (free, no key)."""
    import yfinance as yf

    return yf.Ticker(symbol).dividends
