"""
Filter the whole market down to a ranked, dated shortlist.

The shortlist is only as good as its data, so it is **empty** unless the whole
listing was scanned and nearly all of it has a bar for the last completed
session. Readers use :func:`load_shortlist`, which also refuses an old file.
An empty shortlist means no new entries; it never means "sell".

The ranking is a way of choosing what to look at, not a proven source of
return. Changing it is a trading-rule change: compare on the TUNE years only.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from trading_ai.runtime.calendar import MarketCalendar
from trading_ai.universe.bars import BarStore, UpdateResult
from trading_ai.universe.files import read_json, write_json
from trading_ai.universe.listing import yahoo_symbol

SETTLE = timedelta(minutes=45)      # after the close, before the day's bar is trusted
ADV_DAYS = 20
VOL_DAYS = 63


@dataclass(frozen=True)
class Filters:
    min_price: float = 5.0
    # 1% of this covers a $25,000 order, the largest the trading limits allow.
    min_dollar_volume: float = 5_000_000.0
    min_history: int = 252
    min_volatility: float = 0.03        # below this it is a cash fund: the sweep's job
    max_volatility: float = 1.0         # also catches geared funds the name filter misses
    min_coverage: float = 0.90          # share of the listing with a bar for the session
    size: int = 50


def last_completed_session(now: datetime, calendar: MarketCalendar | None = None) -> str:
    """The latest NYSE session that closed at least ``SETTLE`` ago, as YYYY-MM-DD."""
    calendar = calendar or MarketCalendar()
    closed = [s for s in calendar.sessions_from(now - timedelta(days=14), days=15)
              if s.close + SETTLE <= now]
    return closed[-1].close.astimezone(UTC).date().isoformat()


def metrics(bars: pd.DataFrame) -> dict[str, float]:
    """What the filters and the ranking need, from bars up to the last one."""
    close = bars["close"]
    recent = bars.iloc[-ADV_DAYS:]
    returns = close.iloc[-VOL_DAYS - 1:].pct_change().dropna()
    year_ago, month_ago = (close.iloc[-252], close.iloc[-22]) if len(close) >= 252 else (np.nan,) * 2
    return {
        "price": float(close.iloc[-1]),
        "dollar_volume": float((recent["close"] * recent["volume"]).mean()),
        "history": len(bars),
        "volatility": float(returns.std() * np.sqrt(252)),
        "momentum": float(month_ago / year_ago - 1),       # 12 months, skipping the last
    }


def passes(m: dict[str, float], f: Filters) -> bool:
    return (m["history"] >= f.min_history and m["price"] >= f.min_price
            and m["dollar_volume"] >= f.min_dollar_volume
            and f.min_volatility <= m["volatility"] <= f.max_volatility)


def rank(table: pd.DataFrame, size: int) -> pd.DataFrame:
    """
    Most traded first: an order of attention, not a forecast.

    Compared on the tuning years only (S&P 500 members, 2006-08 and 2020-22,
    top 50 held a month): momentum, momentum over volatility, lowest volatility
    and most traded. None beat holding everything that passed the filters in
    both periods, so the neutral rule stays.
    """
    out = table.assign(score=table["dollar_volume"])
    return out.sort_values(["score", "symbol"], ascending=[False, True]).head(size)


def evaluate(listing: pd.DataFrame, root: Path, session: str, update: UpdateResult | None,
             filters: Filters = Filters()) -> dict[str, Any]:
    """The shortlist document for ``session`` from the bars on disk."""
    store = BarStore(root)
    scanned = listing[listing["excluded"] == ""]
    day = pd.Timestamp(session)
    fresh, rows = 0, []
    for symbol, etf in zip(scanned["symbol"], scanned["etf"]):
        bars = store.read(yahoo_symbol(symbol))
        if bars is None:
            continue
        bars = bars[bars.index <= day]
        if bars.empty or bars.index[-1] != day:
            continue
        fresh += 1
        m = metrics(bars)
        if passes(m, filters):
            rows.append({"symbol": yahoo_symbol(symbol), "etf": bool(etf), **m})

    coverage = fresh / len(scanned) if len(scanned) else 0.0
    reason = ""
    if update is not None and not update.complete:
        reason = f"scan unfinished: {update.stopped}"
    elif coverage < filters.min_coverage:
        reason = f"only {coverage:.0%} of the listing has a bar for {session}"
    picks: list[dict[str, Any]] = []
    if not reason and rows:
        picks = rank(pd.DataFrame(rows), filters.size).to_dict("records")
    return {
        "session": session, "status": "ok" if not reason else "no_entries", "reason": reason,
        "listed": len(listing), "scanned": len(scanned), "fresh": fresh,
        "coverage": round(coverage, 4), "passed": len(rows),
        "filters": asdict(filters), "shortlist": picks,
    }


def save(doc: dict[str, Any], root: Path) -> Path:
    path = root / "shortlist" / f"{doc['session']}.json"
    write_json(path, doc)
    write_json(root / "shortlist" / "latest.json", doc)
    return path


def load_shortlist(root: Path = Path("data/universe"), now: datetime | None = None,
                   calendar: MarketCalendar | None = None) -> list[str]:
    """Symbols new positions may be opened in today. Empty if in any doubt."""
    doc = read_json(root / "shortlist" / "latest.json")
    session = last_completed_session(now or datetime.now(UTC), calendar)
    if doc.get("status") != "ok" or doc.get("session") != session:
        return []
    return [str(row["symbol"]) for row in doc.get("shortlist", [])]
