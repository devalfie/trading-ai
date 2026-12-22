"""
Alpaca as an optional source for the scan: free with a paper account.

Read-only. It asks for the asset list and daily bars and nothing else, so it
cannot place an order. Bars come from the full-market (``sip``) history, which
the free plan serves once it is 15 minutes old; the free real-time feed (IEX)
sees only a few percent of the volume and would misrank everything.

One request covers hundreds of symbols, so every run fetches the whole window
again: no adjusted histories are ever stitched together.
"""

from __future__ import annotations

import os
import random
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from datetime import time as clock_time
from pathlib import Path
from typing import Any

import pandas as pd
import requests
from loguru import logger

from trading_ai.universe import listing
from trading_ai.universe.bars import (
    HISTORY_DAYS,
    BarStore,
    BlockedError,
    NoDataError,
    UpdateResult,
    normalise,
)
from trading_ai.universe.files import read_json, write_json

ASSETS_URL = "https://paper-api.alpaca.markets/v2/assets"    # the paper host, never live
BARS_URL = "https://data.alpaca.markets/v2/stocks/bars"
EXCHANGES = frozenset({"NYSE", "NASDAQ", "ARCA", "AMEX", "BATS"})
MIN_ASSETS = 5000
DELAY = timedelta(minutes=16)      # the free plan refuses newer full-market data

# The asset list has no ETF flag. It only decides who is checked for leverage.
_FUND = re.compile(r"\bET[FN]s?\b|ProShares|Direxion|iShares|GraniteShares|SPDR|Vanguard|Invesco|"
                   r"WisdomTree|Global X|VanEck|First Trust|Roundhill|YieldMax|Defiance|T-Rex|"
                   r"Tradr|Leverage Shares", re.IGNORECASE)


class _BadSymbolError(Exception):
    pass


def credentials(env: Mapping[str, str] = os.environ) -> tuple[str, str] | None:
    key, secret = env.get("ALPACA_API_KEY", ""), env.get("ALPACA_SECRET_KEY", "")
    return (key, secret) if key and secret else None


class Client:
    def __init__(self, key: str, secret: str, get: Callable[..., Any] = requests.get) -> None:
        self._headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
        self._get = get

    def _json(self, url: str, params: dict[str, Any]) -> Any:
        resp = self._get(url, params=params, headers=self._headers, timeout=60)
        if resp.status_code == 429:
            raise BlockedError("HTTP 429 from Alpaca")
        if resp.status_code == 400 and "symbol" in resp.text.lower():
            raise _BadSymbolError(resp.text[:200])
        if resp.status_code != 200:
            raise RuntimeError(f"Alpaca HTTP {resp.status_code}: {resp.text[:200]}")
        return resp.json()

    def listing(self) -> pd.DataFrame:
        """Tradable US stocks and ETFs, in the same shape as the Nasdaq directory."""
        assets = self._json(ASSETS_URL, {"status": "active", "asset_class": "us_equity"})
        if len(assets) < MIN_ASSETS:
            raise listing.ListingError(f"Alpaca listed only {len(assets)} assets")
        rows = []
        for a in assets:
            if not a.get("tradable") or a.get("exchange") not in EXCHANGES:
                continue
            symbol, name = str(a.get("symbol", "")), str(a.get("name") or "")
            etf = a["exchange"] in ("ARCA", "BATS") or bool(_FUND.search(name))
            rows.append({"symbol": symbol, "name": name, "etf": etf,
                         "excluded": listing.exclusion(symbol, name, etf) or ""})
        return pd.DataFrame(rows).sort_values("symbol", ignore_index=True)

    def bars(self, symbols: Sequence[str], start: date, end: datetime) -> dict[str, pd.DataFrame]:
        """Adjusted daily bars; symbols Alpaca has nothing for are absent."""
        params: dict[str, Any] = {
            "symbols": ",".join(symbols), "timeframe": "1Day", "adjustment": "all",
            "feed": "sip", "limit": 10000, "start": start.isoformat(),
            "end": end.strftime("%Y-%m-%dT%H:%M:%SZ")}
        rows: dict[str, list[dict[str, Any]]] = {}
        while True:
            page = self._json(BARS_URL, params)
            for symbol, bars in (page.get("bars") or {}).items():
                rows.setdefault(symbol, []).extend(bars)
            token = page.get("next_page_token")
            if not token:
                break
            params["page_token"] = token
        out = {}
        for symbol, bars in rows.items():
            frame = pd.DataFrame(bars).rename(
                columns={"o": "open", "h": "high", "l": "low", "c": "close", "v": "volume"})
            frame.index = pd.DatetimeIndex(pd.to_datetime(frame["t"], utc=True))
            out[symbol] = frame
        return out


@dataclass
class AlpacaUpdater:
    """The same job and result as :class:`~trading_ai.universe.bars.Updater`."""

    root: Path
    client: Client
    batch: int = 200
    pause: float = 0.4             # the free plan allows 200 requests a minute
    retries: int = 3
    max_failed_batches: int = 3
    cooldown: timedelta = timedelta(minutes=10)
    sleep: Callable[[float], None] = time.sleep
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    def __post_init__(self) -> None:
        self.store = BarStore(self.root)
        self.state_path = self.root / "state.json"

    def _fetch(self, symbols: list[str], session: date) -> dict[str, pd.DataFrame]:
        start = session - timedelta(days=HISTORY_DAYS)
        end = min(datetime.combine(session, clock_time(23, 59, 59), UTC), self.now() - DELAY)
        theirs = {s.replace("-", "."): s for s in symbols}    # stored as BRK-B, asked as BRK.B
        for attempt in range(self.retries + 1):
            try:
                got = self.client.bars(list(theirs), start, end)
                return {theirs[s]: f for s, f in got.items() if s in theirs}
            except _BadSymbolError as exc:
                if len(symbols) == 1:
                    logger.debug(f"Alpaca does not know {symbols[0]}: {exc}")
                    return {}
                half = len(symbols) // 2
                return {**self._fetch(symbols[:half], session),
                        **self._fetch(symbols[half:], session)}
            except Exception as exc:
                if attempt == self.retries:
                    raise
                wait = 20.0 if isinstance(exc, BlockedError) else 2.0
                self.sleep(wait * 2 ** attempt * (1 + random.random() / 4))
        raise AssertionError("unreachable")

    def run(self, symbols: Sequence[str], session: date,
            deadline: datetime | None = None) -> UpdateResult:
        result = UpdateResult(total=len(symbols))
        state = read_json(self.state_path)
        until = state.get("blocked_until")
        if until and self.now() < datetime.fromisoformat(until):
            result.stopped = f"cooling down after a rate limit until {until}"
            return result
        done = set(state.get("done", [])) if state.get("session") == session.isoformat() else set()
        todo = [s for s in symbols if s not in done]
        result.skipped = len(symbols) - len(todo)
        failed_batches = 0

        def save(blocked_until: datetime | None = None) -> None:
            write_json(self.state_path, {
                "session": session.isoformat(), "done": sorted(done),
                "blocked_until": blocked_until.isoformat() if blocked_until else None})

        for start in range(0, len(todo), self.batch):
            batch = todo[start:start + self.batch]
            if deadline is not None and self.now() >= deadline:
                result.stopped = "time limit; run again to continue"
                break
            if start:
                self.sleep(self.pause)
            try:
                frames = self._fetch(batch, session)
            except BlockedError as exc:
                result.stopped = f"rate limited: {exc}"
            except Exception as exc:  # noqa: BLE001 - one bad batch must not end the scan
                failed_batches += 1
                result.failed += len(batch)
                if len(result.errors) < 5:
                    result.errors.append(f"{batch[0]}..: {type(exc).__name__}: {exc}"[:200])
                if failed_batches >= self.max_failed_batches:
                    result.stopped = f"{failed_batches} batches failed in a row"
            else:
                failed_batches = 0
                for symbol in batch:
                    done.add(symbol)
                    try:
                        frame = normalise(frames.get(symbol, pd.DataFrame()), session)
                    except NoDataError:
                        result.missing += 1
                        continue
                    self.store.write(symbol, frame)
                    result.fetched += 1
                save()
                logger.info(f"Scan: {len(done)}/{len(symbols)} symbols")
            if result.stopped:
                logger.warning(f"Scan stopped: {result.stopped}")
                save(self.now() + self.cooldown)
                return result
        save()
        return result
