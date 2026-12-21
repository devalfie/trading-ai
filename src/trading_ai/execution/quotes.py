"""
Bid/ask quotes for execution.

``QuoteSource.get(symbol)`` always returns a usable :class:`Quote`: the real
top of book when the broker has one (Alpaca stocks), otherwise the last price
with an assumed half spread (paper broker, crypto, or a failed quote call).
``Quote.source`` says which, and is stored with every TCA row.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from loguru import logger


@dataclass(frozen=True, slots=True)
class Quote:
    symbol: str
    bid: float
    ask: float
    timestamp: datetime
    source: str = "broker"          # broker | last

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def spread_bps(self) -> float:
        return (self.ask - self.bid) / self.mid * 10_000 if self.mid > 0 else 0.0


class QuoteSource(Protocol):
    def get(self, symbol: str) -> Quote: ...


def _valid(bid: float | None, ask: float | None) -> bool:
    return bid is not None and ask is not None and 0 < bid <= ask


class LastPriceQuotes:
    """Quote synthesised from the broker's last price: mid = last, +/- half spread."""

    def __init__(self, broker: Any, half_spread_bps: float = 1.0) -> None:
        self._broker = broker
        self._half = half_spread_bps / 10_000

    def get(self, symbol: str) -> Quote:
        px = float(self._broker.get_latest_price(symbol))
        return Quote(symbol, px * (1 - self._half), px * (1 + self._half),
                     datetime.now(UTC), source="last")


class AlpacaQuotes:
    """
    Latest NBBO-ish quote from Alpaca's data API (``ALPACA_DATA_FEED``, iex on
    the free plan), falling back to :class:`LastPriceQuotes` for crypto, a
    missing or crossed quote, or any error.
    """

    def __init__(self, broker: Any, half_spread_bps: float = 1.0) -> None:
        self._broker = broker
        self._fallback = LastPriceQuotes(broker, half_spread_bps)

    def get(self, symbol: str) -> Quote:
        data = getattr(self._broker, "_data", None)
        if data is None or "/" in symbol or symbol.upper().endswith("-USD"):
            return self._fallback.get(symbol)
        try:
            from alpaca.data.requests import StockLatestQuoteRequest
            params: dict[str, Any] = {"symbol_or_symbols": symbol}
            feed = getattr(self._broker, "_data_feed", None)
            if feed:
                params["feed"] = feed
            raw = data.get_stock_latest_quote(StockLatestQuoteRequest(**params))[symbol]
            bid, ask = float(raw.bid_price or 0), float(raw.ask_price or 0)
            if _valid(bid, ask):
                ts = getattr(raw, "timestamp", None) or datetime.now(UTC)
                return Quote(symbol, bid, ask, ts, source="broker")
        except Exception as exc:  # noqa: BLE001 - any data error falls back to last price
            logger.debug(f"Quote for {symbol} unavailable ({type(exc).__name__}: {exc})")
        return self._fallback.get(symbol)


def default_quotes(broker: Any, half_spread_bps: float = 1.0) -> QuoteSource:
    """Alpaca quotes for an Alpaca broker, last-price quotes for anything else."""
    if type(broker).__name__ == "AlpacaBroker":
        return AlpacaQuotes(broker, half_spread_bps)
    return LastPriceQuotes(broker, half_spread_bps)
