"""Where the prices come from. Every source is pinned to one commit."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Source:
    key: str
    repo: str
    commit: str
    paths: tuple[str, ...]     # what the build checks out
    licence: str
    vintage: str               # date the files were saved: tickers mean what they meant that day
    note: str


SOURCES = {s.key: s for s in (
    Source("sp500", "fja05680/sp500", "5528e0de5a52944203e59afb639d1f52e846f94c",
           ("S&P 500 Ticker Intervals.csv", "inputs/sp500_changes.csv", "LICENSE"),
           "MIT", "2026-12-21",
           "S&P 500 membership since 1996 with point-in-time tickers, renames and exit reasons."),
    Source("qstk", "QuantSoftware/QuantSoftwareToolkit",
           "0eb2c7a776c259a087fdcac1d3ff883eb0b5516c",
           ("QSTK/QSData/Yahoo", "LICENSE.txt"),
           "New BSD (toolkit); prices originate from Yahoo Finance", "2012-09-12",
           "Saved in 2012, so it still has companies that failed or were bought afterwards. Also "
           "contains made-up SINE_* series; only index members are read from it."),
    Source("stooq2017", "masaok/kaggle-boris-huge-stock-market-dataset",
           "3397c3fddd868ddf3d6539c302771dba2ccc788d", ("ETFs", "Stocks"),
           "None stated in this mirror of the Kaggle 'Huge Stock Market Dataset'", "2017-11-10",
           "Adjusted for splits and dividends. Listed companies only, as of November 2017."),
    Source("brownbear", "fja05680/brownbear", "4e9cde8102829208a00d576cbd50685083d4a590",
           ("symbol-cache", "LICENSE"),
           "MIT (code); prices originate from Yahoo Finance", "2026-08-28",
           "2019-01 to 2026-08 with Adj Close."),
    Source("herding", "HerdingAI/stock-price-returns",
           "e58de84b37a85d6c0fb95cad4f52146fc4f0cb97", ("output/daily_prices.parquet", "LICENSE"),
           "MIT; prices originate from Yahoo Finance", "2026-07-17",
           "Adjusted closes only: used to cross-check the others, never traded on."),
)}
