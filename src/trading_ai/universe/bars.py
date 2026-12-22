"""
Daily bars for every listed symbol, one Parquet file each, updated in place.

* Incremental: only the last few days are fetched. Prices are split and
  dividend adjusted, so if the overlap no longer matches what is on disk the
  whole history is fetched again rather than mixing two adjustment bases.
* Polite: a random pause between requests and exponential backoff.
* Circuit breaker: HTTP 429/999, or a long run of failures, stops the run and
  blocks new attempts for an hour.
* Resumable: finished symbols are recorded, so a restart carries on.
"""

from __future__ import annotations

import random
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pandas as pd
from loguru import logger

from trading_ai.universe.files import read_json, replace_atomically, write_json

COLUMNS = ["open", "high", "low", "close", "volume"]
HISTORY_DAYS = 800          # calendar days kept: about 550 bars
OVERLAP_DAYS = 10
ADJUSTMENT_TOLERANCE = 0.001

Fetch = Callable[[str, date, date], pd.DataFrame]    # (symbol, first day, last day)


class BlockedError(Exception):
    """The vendor is refusing requests (rate limit)."""


class NoDataError(Exception):
    """The vendor has nothing for this symbol."""


_BLOCKED = re.compile(r"too many requests|rate.?limit|status_code\s*=?\s*(429|999)|"
                      r"\b(429|999) (client|server) error", re.IGNORECASE)


def yahoo_fetch(symbol: str, start: date, end: date) -> pd.DataFrame:
    """Adjusted daily bars from Yahoo (free, no key)."""
    import yfinance as yf
    from yfinance.exceptions import YFTickerMissingError

    yf.config.debug.hide_exceptions = False
    try:
        frame = yf.Ticker(symbol).history(start=start, end=end + timedelta(days=1),
                                          interval="1d", auto_adjust=True, actions=False,
                                          timeout=20)
    except Exception as exc:
        if _BLOCKED.search(f"{type(exc).__name__} {exc}"):
            raise BlockedError(str(exc)) from exc
        if isinstance(exc, YFTickerMissingError):
            raise NoDataError(str(exc)) from exc
        raise
    return frame


def normalise(frame: pd.DataFrame, last: date) -> pd.DataFrame:
    """Lower-case OHLCV indexed by day, nothing after ``last`` (no half-made bars)."""
    if frame is None or frame.empty:
        raise NoDataError("empty")
    out = frame.rename(columns=str.lower)[COLUMNS].astype(float)
    index = pd.DatetimeIndex(out.index)
    if index.tz is not None:
        index = index.tz_localize(None)     # keep the exchange's date
    out.index = index.normalize().rename("date")
    out = out[~out.index.duplicated(keep="last")].sort_index()
    out = out[(out["close"] > 0) & (out.index <= pd.Timestamp(last))]
    if out.empty:
        raise NoDataError("no usable rows")
    return out


class BarStore:
    def __init__(self, root: Path) -> None:
        self.folder = root / "bars"

    def path(self, symbol: str) -> Path:
        # The prefix matters: CON, PRN and AUX are tickers, and device names on Windows.
        return self.folder / f"s-{symbol}.parquet"

    def read(self, symbol: str) -> pd.DataFrame | None:
        path = self.path(symbol)
        if not path.is_file():
            return None
        try:
            return pd.read_parquet(path)
        except (OSError, ValueError) as exc:     # damaged: fetch it again
            logger.warning(f"Unreadable bars for {symbol}: {exc}")
            return None

    def write(self, symbol: str, frame: pd.DataFrame) -> None:
        replace_atomically(self.path(symbol),
                           lambda tmp: frame.to_parquet(tmp, compression="zstd"))


def merged(old: pd.DataFrame, new: pd.DataFrame) -> pd.DataFrame | None:
    """``old`` extended by ``new``, or None if they cannot safely be joined."""
    shared = old.index.intersection(new.index)
    if shared.empty:
        return None
    drift = (new.loc[shared, "close"] / old.loc[shared, "close"] - 1).abs().max()
    if not drift <= ADJUSTMENT_TOLERANCE:        # split or dividend since last time
        return None
    return pd.concat([old[old.index < new.index[0]], new])


@dataclass
class UpdateResult:
    total: int
    fetched: int = 0
    skipped: int = 0            # already up to date or already tried today
    missing: int = 0            # vendor has no data
    failed: int = 0
    stopped: str = ""           # why the run ended early, "" if it finished
    errors: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return not self.stopped


@dataclass
class Updater:
    root: Path
    fetch: Fetch = yahoo_fetch
    batch: int = 100                    # progress is saved this often
    pause: float = 0.25                 # seconds between requests, plus up to the same again
    batch_pause: float = 5.0
    retries: int = 3
    backoff: float = 30.0               # first wait after "too many requests", then doubled
    max_failures_in_a_row: int = 30
    cooldown: timedelta = timedelta(hours=1)
    sleep: Callable[[float], None] = time.sleep
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    def __post_init__(self) -> None:
        self.store = BarStore(self.root)
        self.state_path = self.root / "state.json"

    def _download(self, symbol: str, start: date, session: date) -> pd.DataFrame:
        for attempt in range(self.retries + 1):
            try:
                return normalise(self.fetch(symbol, start, session), session)
            except NoDataError:
                raise
            except Exception as exc:
                if attempt == self.retries:
                    raise
                wait = self.backoff if isinstance(exc, BlockedError) else 2.0
                self.sleep(wait * 2 ** attempt * (1 + random.random() / 4))
        raise AssertionError("unreachable")

    def _update_one(self, symbol: str, session: date) -> None:
        full_from = session - timedelta(days=HISTORY_DAYS)
        old = self.store.read(symbol)
        frame = None
        if old is not None and not old.empty:
            since = max(full_from, old.index[-1].date() - timedelta(days=OVERLAP_DAYS))
            frame = merged(old, self._download(symbol, since, session))
        if frame is None:
            frame = self._download(symbol, full_from, session)
        self.store.write(symbol, frame[frame.index >= pd.Timestamp(full_from)])

    def run(self, symbols: Sequence[str], session: date,
            deadline: datetime | None = None) -> UpdateResult:
        """Bring every symbol up to ``session``. Safe to call again after any stop."""
        result = UpdateResult(total=len(symbols))
        state = read_json(self.state_path)
        until = state.get("blocked_until")
        if until and self.now() < datetime.fromisoformat(until):
            result.stopped = f"cooling down after a rate limit until {until}"
            return result
        same_day = state.get("session") == session.isoformat()
        done = set(state.get("done", [])) if same_day else set()
        in_a_row = 0

        def save(blocked_until: datetime | None = None) -> None:
            write_json(self.state_path, {
                "session": session.isoformat(), "done": sorted(done),
                "blocked_until": blocked_until.isoformat() if blocked_until else None})

        requested = 0
        unconfirmed: list[str] = []      # "no data" answers not yet followed by a success
        for symbol in symbols:
            if symbol in done:
                result.skipped += 1
                continue
            if deadline is not None and self.now() >= deadline:
                result.stopped = "time limit; run again to continue"
                break
            if requested:
                self.sleep(self.pause * (1 + random.random()))
                if requested % self.batch == 0:
                    save()
                    self.sleep(self.batch_pause)
                    logger.info(f"Scan: {len(done)}/{len(symbols)} symbols")
            requested += 1
            try:
                self._update_one(symbol, session)
            except NoDataError:
                # A blocked or offline vendor also looks like this, so it counts
                # towards the breaker and is only final if something succeeds later.
                unconfirmed.append(symbol)
                result.missing += 1
                in_a_row += 1
            except BlockedError as exc:
                result.stopped = f"rate limited: {exc}"
            except Exception as exc:  # noqa: BLE001 - one bad symbol must not end the scan
                result.failed += 1
                in_a_row += 1
                if len(result.errors) < 5:
                    result.errors.append(f"{symbol}: {type(exc).__name__}: {exc}"[:200])
            else:
                result.fetched += 1
                in_a_row = 0
                done.add(symbol)
                done.update(unconfirmed)
                unconfirmed.clear()
            if in_a_row >= self.max_failures_in_a_row:
                result.stopped = f"{in_a_row} failures in a row"
            if result.stopped:
                logger.warning(f"Scan stopped: {result.stopped}")
                save(self.now() + self.cooldown)
                return result
        save()
        return result
