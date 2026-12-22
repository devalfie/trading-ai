"""
Pay dividends into the paper account.

Call :meth:`DividendPayer.run` once a day with a feed of ``{ex_date: per_share}``
per symbol. Each dividend is paid once, also across restarts.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
from loguru import logger

from trading_ai.brokers.paper import PaperBroker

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


def yfinance_dividends(symbol: str) -> pd.Series:
    """Dividend history from Yahoo (free, no key)."""
    import yfinance as yf

    return yf.Ticker(symbol).dividends
