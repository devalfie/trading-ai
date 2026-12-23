"""
A monthly reminder, sent to the phone, of which of five London-listed funds a
trend rule would hold. It never trades: this module has no broker.

The rule is not written here: it is ``research.uk_trend.target_weights``, the
same code the research tested (Faber's 10-month average on month-end closes).

Off unless ``TRADING_FUND_SIGNAL_ENABLED``. Every signal is appended to a JSON
lines file, so it can be checked against what happened later.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
from loguru import logger

from trading_ai.notify.background import BackgroundNotifier
from trading_ai.notify.base import Alert, Notifier
from trading_ai.notify.webpush import CombinedNotifier
from trading_ai.research import uk_trend

FUNDS = tuple(uk_trend.FUNDS)
MONTHS = uk_trend.MONTHS
LONDON = ZoneInfo("Europe/London")
RETRY = timedelta(hours=6)
COMPLAIN_FROM_DAY = 5        # before this a missing new month may just be a holiday
CAVEAT = ("A tested rule, not advice. It may soften falls, but has not been shown to earn "
          "more than just holding these funds, and results may be luck. Cash paid about 4% "
          "in December 2026.")

Fetch = Callable[[str, datetime, datetime], "pd.Series[float]"]


class StalePricesError(Exception):
    """The prices can't be trusted for this month's signal."""


def hold_at_last_month_end(closes: Mapping[str, pd.Series], month: str) -> dict[str, Any]:
    """
    The rule applied to daily closes (indexed by London date) at the last
    month-end before ``month`` ("2027-01"). Stricter than the research about
    what it accepts: last month must be complete, with no month left out.
    """
    first = pd.Timestamp(f"{month}-01")
    wanted = pd.period_range(end=pd.Period(month, "M") - 1, periods=MONTHS, freq="M")
    try:
        weights = uk_trend.target_weights(closes, first)
        monthly = {}
        for fund in FUNDS:
            prices = uk_trend.clean(closes[fund])
            if not (prices.index >= first).any():
                raise StalePricesError(f"{fund} has nothing from this month yet")
            last_months = uk_trend.month_end_closes(prices, first).tail(MONTHS)
            if list(last_months.index) != list(wanted):
                raise StalePricesError(f"{fund} is missing some of the last {MONTHS} months")
            monthly[fund] = (last_months, prices[prices.index < first].index[-1])
    except ValueError as exc:
        raise StalePricesError(str(exc)) from exc
    last_days = {day for _, day in monthly.values()}
    if len(last_days) != 1:
        raise StalePricesError("last month's final prices are not all in")
    return {
        "as_of": max(last_days).date().isoformat(),
        "weight": uk_trend.WEIGHT,
        "hold": [f for f in FUNDS if weights[f] > 0],
        "closes": {f: float(monthly[f][0].iloc[-1]) for f in FUNDS},
        "averages": {f: float(monthly[f][0].mean()) for f in FUNDS},
    }


def _short(funds: list[str]) -> str:
    return ", ".join(f.removesuffix(".L") for f in funds) or "none"


def compose(record: dict[str, Any], previous: dict[str, Any] | None) -> Alert:
    hold = record["hold"]
    cash = [f for f in FUNDS if f not in hold]
    if previous is None:
        changed = "First signal, so nothing to compare."
    else:
        bought = [f for f in hold if f not in previous["hold"]]
        sold = [f for f in previous["hold"] if f not in hold]
        changed = ("No change from last time." if not bought and not sold else
                   "Changed: " + "; ".join(
                       text for text, funds in (
                           (f"now hold {_short(bought)}", bought),
                           (f"now cash {_short(sold)}", sold)) if funds) + ".")
    month = datetime.strptime(record["month"], "%Y-%m").strftime("%B %Y")
    return Alert(
        title=f"Monthly fund signal: {month}",
        message=(f"Hold ({record['weight']:.0%} of the account each): {_short(hold)}. "
                 f"Cash: {_short(cash)}. {changed} "
                 f"Prices to {record['as_of']}. {CAVEAT}"),
        kind="fund_signal")


def yahoo_closes(symbol: str, start: datetime, end: datetime) -> pd.Series:
    from trading_ai.core.models import TimeFrame
    from trading_ai.data.providers.yfinance_provider import YFinanceProvider

    bars = YFinanceProvider(auto_adjust=True, disk_cache=False).get_bars(
        symbol, TimeFrame.D1, start, end)
    close = bars["close"]
    close.index = pd.DatetimeIndex(close.index).tz_convert(LONDON).tz_localize(None).normalize()
    return close[~close.index.duplicated(keep="last")]


def _direct(notifier: Notifier | None) -> Notifier | None:
    """
    The senders behind any background queue. A queue answers True on accepting an
    alert; this runs on its own thread and needs to know it reached the phone.
    """
    if isinstance(notifier, BackgroundNotifier):
        return _direct(notifier.inner)
    if isinstance(notifier, CombinedNotifier):
        return CombinedNotifier(*(x for n in notifier.notifiers if (x := _direct(n))))
    return notifier


class FundSignal:
    """
    Parameters
    ----------
    notifier : where the phone message goes (None = recorded, and sent once there is one)
    record   : the JSON lines file of past signals
    fetch    : daily closes for one fund, indexed by London date
    """

    def __init__(self, notifier: Notifier | None, record: Path,
                 fetch: Fetch = yahoo_closes) -> None:
        self.notifier = _direct(notifier)
        self.record = record
        self.fetch = fetch
        self._next_try: datetime | None = None
        self._sent = ""          # month already on the phone, even if noting it failed
        self._worker: threading.Thread | None = None

    def tick(self, now: datetime) -> None:
        """Engine hook: cheap, and never waits for the download."""
        if ((self._next_try is not None and now < self._next_try)
                or (self._worker is not None and self._worker.is_alive())):
            return
        self._next_try = now + RETRY
        self._worker = threading.Thread(target=self.run, args=(now,), name="fund-signal",
                                        daemon=True)
        self._worker.start()

    def run(self, now: datetime) -> bool:
        """Work out and send this month's signal if not done. True if sent now."""
        try:
            return self._run(now)
        except Exception as exc:  # noqa: BLE001 - a reminder must not disturb anything
            logger.warning(f"Monthly fund signal failed: {exc}")
            return False

    def _run(self, now: datetime) -> bool:
        local = now.astimezone(LONDON)
        month = local.strftime("%Y-%m")
        lines = self._lines()
        if self._sent == month or any(x.get("sent") and x["month"] == month for x in lines):
            return False
        signals = [x for x in lines if "hold" in x]
        record = next((x for x in signals if x["month"] == month), None)
        if record is None:
            try:
                record = {"month": month, "computed_at": now.isoformat(),
                          **hold_at_last_month_end(self._closes(now), month)}
            except Exception as exc:  # noqa: BLE001 - stale, missing or no connection
                logger.warning(f"Monthly fund signal not ready: {exc}")
                self._complain(month, local.day, str(exc), lines)
                return False
            self._append(record)
        previous = next((x for x in reversed(signals) if x["month"] < month), None)
        alert = compose(record, previous)
        logger.info(f"{alert.title}. {alert.message}")
        if self.notifier is None or not self.notifier.send(alert):
            return False        # not on the phone yet: try again, from the saved signal
        self._sent = month
        self._append({"month": month, "sent": True})
        return True

    def _closes(self, now: datetime) -> dict[str, pd.Series]:
        start = now - timedelta(days=31 * (MONTHS + 3))
        return {fund: self.fetch(fund, start, now) for fund in FUNDS}

    def _complain(self, month: str, day: int, why: str, lines: list[dict[str, Any]]) -> None:
        """Say once a month that there is no signal, when it is properly late."""
        if (day < COMPLAIN_FROM_DAY or self.notifier is None
                or any(x.get("problem") and x.get("month") == month for x in lines)):
            return
        if self.notifier.send(Alert(
                title="Monthly fund signal not sent",
                message=f"Prices are stale or missing ({why[:200]}). It will keep trying. "
                        "Nothing was traded.", kind="fund_signal")):
            self._append({"month": month, "problem": why[:200]})

    def _lines(self) -> list[dict[str, Any]]:
        if not self.record.exists():
            return []
        out = []
        for line in self.record.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                entry = None
            if isinstance(entry, dict) and isinstance(entry.get("month"), str):
                out.append(entry)
            else:
                logger.warning("Monthly fund signal: skipping an unreadable record line")
        return out

    def _append(self, entry: dict[str, Any]) -> None:
        self.record.parent.mkdir(parents=True, exist_ok=True)
        with self.record.open("a+b") as fh:
            end = fh.seek(0, os.SEEK_END)
            if end:
                fh.seek(end - 1)
                if fh.read(1) != b"\n":     # a write cut short: keep ours on its own line
                    fh.write(b"\n")
            fh.write((json.dumps(entry) + "\n").encode())


def enabled(env: Mapping[str, str] | None = None) -> bool:
    e = os.environ if env is None else env
    return e.get("TRADING_FUND_SIGNAL_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")
