"""
A second price source for when the free one fails: Alpaca's free IEX feed, only
when the account keys are present. No source that needs no key was fit to use.

It is trusted only after its recent daily closes agree with the last ones the
main source gave. With nothing to compare, or a disagreement (a split, a wrong
symbol, bad rows), nothing is returned and the engine does not trade: the main
source's failure stands.

Daily bars are the main source's history with only the missing days taken from
the backup, so decisions still rest on the prices that were tested. IEX sees a
small part of all trading, so the added days' volume is scaled up by how the two
sources compared on earlier days; it remains an estimate.
"""

from __future__ import annotations

import os
import re
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
from loguru import logger

from trading_ai.core.exceptions import DataError
from trading_ai.core.models import TimeFrame
from trading_ai.data.freshness import missing_session
from trading_ai.data.providers.base import DataProvider, to_utc
from trading_ai.runtime.calendar import NEW_YORK, MarketCalendar

TOLERANCE = 0.01            # IEX's last trade against the official close
COMPARE_DAYS = 10
MIN_COMMON_DAYS = 5
_PRICES = ["open", "high", "low", "close"]


def _days(df: pd.DataFrame) -> pd.Index:
    return pd.Index(pd.DatetimeIndex(df.index).date)


def compare(reference: pd.DataFrame, other: pd.DataFrame) -> str | None:
    """Why ``other`` can't be trusted against ``reference``, or None."""
    ref = pd.Series(reference["close"].to_numpy(), index=_days(reference))
    new = pd.Series(other["close"].to_numpy(), index=_days(other))
    common = ref.index.intersection(new.index)[-COMPARE_DAYS:]
    if len(common) < MIN_COMMON_DAYS:
        return f"only {len(common)} recent day(s) to compare"
    gap = (new[common] / ref[common] - 1).abs()
    if gap.max() > TOLERANCE:
        return f"closes differ by {gap.max():.1%} on {gap.idxmax()}"
    return None


class BackupProvider(DataProvider):
    """``primary``, with ``backup`` standing in when it fails. Daily and 1-minute bars."""

    def __init__(self, primary: Any, backup: Any,
                 record: Callable[..., Any] | None = None,
                 store: Path | None = Path("data/price_reference"),
                 calendar: MarketCalendar | None = None,
                 lead: timedelta = timedelta(minutes=15),
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC),
                 primary_timeout: float = 15.0) -> None:
        super().__init__(cache_ttl_seconds=0)     # each source keeps its own cache
        self.name = primary.name
        self.primary, self.backup = primary, backup
        self._record = record
        self._store = store
        self._calendar = calendar or MarketCalendar()
        self._lead = lead
        self._clock = clock
        self._timeout = primary_timeout
        self._reference: dict[str, pd.DataFrame] = {}
        self.in_use: set[str] = set()
        self._refused: dict[str, str] = {}

    def _fetch(self, symbol: str, timeframe: TimeFrame, start: datetime,
               end: datetime) -> pd.DataFrame:
        raise NotImplementedError("get_bars is overridden")

    def get_bars(self, symbol: str, timeframe: TimeFrame, start: datetime,
                 end: datetime | None = None, limit: int | None = None) -> pd.DataFrame:
        if timeframe not in (TimeFrame.D1, TimeFrame.M1):
            return self.primary.get_bars(symbol, timeframe, start, end, limit)
        daily = timeframe is TimeFrame.D1
        df, error = self._ask_primary(symbol, timeframe, start, end)
        behind = daily and df is not None and not df.empty and missing_session(
            df, symbol, self._clock(), timeframe, self._calendar, self._lead) is not None
        if daily and df is not None and not df.empty:
            self._remember(symbol, df)      # its days are good even when one is missing
        if df is not None and not df.empty and not behind:
            if daily:
                self._main_is_back(symbol)
        else:
            substitute = self._substitute(symbol, timeframe, start, end, df)
            if substitute is not None:
                df = substitute
            elif error is not None:
                raise error
        assert df is not None
        return df.tail(limit) if limit else df

    def _ask_primary(self, symbol: str, timeframe: TimeFrame, start: datetime,
                     end: datetime | None) -> tuple[pd.DataFrame | None, BaseException | None]:
        """Bounded, so a hanging source leaves time to ask the other one."""
        box: dict[str, Any] = {}

        def work() -> None:
            try:
                box["df"] = self.primary.get_bars(symbol, timeframe, start, end)
            except Exception as exc:  # noqa: BLE001 - re-raised if there is no substitute
                box["error"] = exc

        worker = threading.Thread(target=work, name=f"primary-{symbol}", daemon=True)
        worker.start()
        worker.join(self._timeout)
        if worker.is_alive():
            return None, DataError("The price source did not answer", {"symbol": symbol})
        return box.get("df"), box.get("error")

    def _substitute(self, symbol: str, timeframe: TimeFrame, start: datetime,
                    end: datetime | None, partial: pd.DataFrame | None) -> pd.DataFrame | None:
        reference = self._finished(partial) if partial is not None and not partial.empty \
            else self._load(symbol)
        if reference is None or reference.empty:
            self._refuse(symbol, "no earlier prices from the main source to check it by")
            return None
        now = self._clock()
        first = to_utc(start)
        assert first is not None
        try:
            since = pd.Timestamp(reference.index[-1]).to_pydatetime() - timedelta(days=30)
            days = self.backup.get_bars(symbol, TimeFrame.D1, min(first, since)
                                        if timeframe is TimeFrame.D1 else since, end)
            why = compare(reference, days)
            if why is not None:
                self._refuse(symbol, why)
                return None
            if timeframe is TimeFrame.M1:
                out = self.backup.get_bars(symbol, timeframe, start, end)
            else:
                out = self._splice(reference, days)
                out = out[out.index >= pd.Timestamp(first)]
                if missing_session(out, symbol, now, timeframe, self._calendar,
                                   self._lead) is not None:
                    self._refuse(symbol, "it lacks the latest day too")
                    return None
        except Exception as exc:  # noqa: BLE001 - the main source's failure then stands
            self._refuse(symbol, f"it failed too ({type(exc).__name__})")
            return None
        if out.empty:
            return None
        self._using(symbol)
        return out

    @staticmethod
    def _splice(reference: pd.DataFrame, backup: pd.DataFrame) -> pd.DataFrame:
        newer = backup[_days(backup) > _days(reference)[-1]].copy()
        seen = dict(zip(_days(backup), backup["volume"], strict=True))
        ratios = [v / seen[d] for d, v in zip(_days(reference), reference["volume"], strict=True)
                  if seen.get(d, 0) > 0][-COMPARE_DAYS:]
        if ratios:
            newer["volume"] = newer["volume"] * float(pd.Series(ratios).median())
        return pd.concat([reference, newer])

    # ── the main source's last good days ─────────────────────

    def _finished(self, df: pd.DataFrame) -> pd.DataFrame:
        """Without today's bar, which is still forming."""
        return df[_days(df) < self._clock().astimezone(NEW_YORK).date()]

    def _path(self, symbol: str) -> Path | None:
        safe = re.sub(r"[^A-Z0-9.=^-]", "_", symbol.upper())
        return None if self._store is None else self._store / f"{safe}.csv"

    def _remember(self, symbol: str, df: pd.DataFrame) -> None:
        done = self._finished(df)
        old = self._load(symbol)
        # A short request (a price check) must not replace the long history.
        if done.empty or (old is not None and (done.equals(old) or len(done) < len(old) / 2)):
            return
        self._reference[symbol] = done
        path = self._path(symbol)
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            done.to_csv(tmp, encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            logger.debug(f"Price reference not saved for {symbol}: {exc}")

    def _load(self, symbol: str) -> pd.DataFrame | None:
        if symbol in self._reference:
            return self._reference[symbol]
        path = self._path(symbol)
        if path is None or not path.exists():
            return None
        try:
            df = pd.read_csv(path, index_col=0, encoding="utf-8")
            df.index = pd.to_datetime(df.index, utc=True)
            return df[[*_PRICES, "volume"]]
        except (OSError, ValueError, KeyError) as exc:
            logger.warning(f"Price reference for {symbol} unreadable: {exc}")
            return None

    # ── telling the owner ────────────────────────────────────

    def _tell(self, message: str, symbol: str, level: str) -> None:
        logger.warning(message)
        if self._record is not None:
            self._record("backup_data", message, level=level, symbol=symbol)

    def _using(self, symbol: str) -> None:
        self._refused.pop(symbol, None)
        if symbol not in self.in_use:
            self.in_use.add(symbol)
            self._tell(f"{symbol}: the main price source failed, so prices now come from the "
                       f"backup (Alpaca), which agrees on recent closes", symbol, "warning")

    def _main_is_back(self, symbol: str) -> None:
        self._refused.pop(symbol, None)
        if symbol in self.in_use:
            self.in_use.discard(symbol)
            self._tell(f"{symbol}: back on the main price source", symbol, "info")

    def _refuse(self, symbol: str, why: str) -> None:
        today = self._clock().date().isoformat()
        if self._refused.get(symbol) != today:       # once a day, not once a retry
            self._refused[symbol] = today
            self._tell(f"{symbol}: the main price source failed and the backup is not used: "
                       f"{why}", symbol, "warning")


def with_backup(provider: Any, record: Callable[..., Any] | None = None) -> Any:
    """``provider`` with the backup behind it, when it is Yahoo and keys are present."""
    if (getattr(provider, "name", "") != "yfinance"
            or not os.environ.get("ALPACA_API_KEY") or not os.environ.get("ALPACA_SECRET_KEY")):
        return provider
    try:
        import alpaca.data  # noqa: F401
    except ImportError:
        return provider
    from trading_ai.data.providers.alpaca_provider import AlpacaDataProvider

    # IEX whatever the account's setting: it is what a free account may read.
    return BackupProvider(provider, AlpacaDataProvider(data_feed="iex"), record)
