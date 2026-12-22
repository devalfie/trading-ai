"""The daily whole-market scan: no network, invented prices."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest
import requests
from click.testing import CliRunner

from trading_ai.universe import listing, scan
from trading_ai.universe.bars import (
    BarStore,
    BlockedError,
    NoDataError,
    Updater,
    merged,
    normalise,
    yahoo_fetch,
)

SESSION = date(2026, 12, 21)                       # a Monday
AFTER_CLOSE = datetime(2026, 12, 21, 23, 0, tzinfo=UTC)
FOOTER = "File Creation Time: 1221202618:00|||||||"


def bars(end: date = SESSION, days: int = 300, price: float = 50.0, volume: float = 1e6,
         wobble: float = 0.01) -> pd.DataFrame:
    index = pd.bdate_range(end=end, periods=days, name="date")
    close = price * (1 + wobble * np.where(np.arange(days) % 2, 1, -1))
    return pd.DataFrame({"open": close, "high": close, "low": close, "close": close,
                         "volume": volume}, index=index)


class Vendor:
    """Serves ``data``; ``fail`` maps a symbol to the exception it raises."""

    def __init__(self, data: dict[str, pd.DataFrame], fail: dict[str, Exception] | None = None):
        self.data, self.fail = data, fail or {}
        self.calls: list[tuple[str, date, date]] = []

    def __call__(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        self.calls.append((symbol, start, end))
        if symbol in self.fail:
            raise self.fail[symbol]
        if symbol not in self.data:
            raise NoDataError(symbol)
        frame = self.data[symbol]
        return frame[(frame.index >= pd.Timestamp(start)) & (frame.index <= pd.Timestamp(end))]


def updater(tmp_path, vendor, **kw) -> Updater:
    kw.setdefault("sleep", lambda _: None)
    kw.setdefault("now", lambda: AFTER_CLOSE)
    return Updater(tmp_path, fetch=vendor, **kw)


def table(*symbols: str) -> pd.DataFrame:
    return pd.DataFrame({"symbol": list(symbols), "name": list(symbols), "etf": False,
                         "excluded": ""})


# ── listing ──────────────────────────────────────────────────


@pytest.mark.parametrize("symbol,name,etf", [
    ("AAPL", "Apple Inc. - Common Stock", False),
    ("BRK.B", "Berkshire Hathaway Inc. New Common Stock", False),
    ("BABA", "Alibaba Group American Depositary Shares each representing eight Ordinary share", False),
    ("UTHR", "United Therapeutics Corporation - Common Stock", False),
    ("EPD", "Enterprise Products Partners L.P. Common Units", False),
    ("BULL", "Webull Corporation - Class A Ordinary Shares", False),
    ("SGOV", "iShares 0-3 Month Treasury Bond ETF", True),
    ("VCSH", "Vanguard Short-Term Corporate Bond ETF", True),
    ("MINT", "PIMCO Enhanced Short Maturity Active ETF", True),
    ("GSY", "Invesco Ultra Short Duration ETF", True),
    ("JPST", "JPMorgan Ultra-Short Income ETF", True),
    ("DUSB", "Dimensional Ultrashort Fixed Income ETF", True),
    ("FTLS", "First Trust Long/Short Equity ETF", True),
    ("PFF", "iShares Preferred and Income Securities ETF", True),
    ("STEN", "iShares Large Cap 10% Target Buffer Sep ETF", True),
])
def test_ordinary_securities_are_scanned(symbol, name, etf):
    assert listing.exclusion(symbol, name, etf) is None


@pytest.mark.parametrize("symbol,name,etf", [
    ("ABCDW", "Acme Corp. - Warrant", False),
    ("ABCDU", "Acme Acquisition Corp. - Units", False),
    ("ABCDR", "Acme Acquisition Corp. - Rights", False),
    ("BAC$K", "Bank of America Preferred Series K", False),
    ("WFC.L", "Wells Fargo Depositary Shares, each representing a 1/1000th interest", False),
    ("ABC", "Acme Corp 6.25% Senior Notes due 2040", False),
    ("../X", "Path Traversal Inc.", False),
    ("TQQQ", "ProShares UltraPro QQQ", True),
    ("SSO", "ProShares Ultra S&P500", True),
    ("SH", "ProShares Short S&P500", True),
    ("SQQQ", "ProShares UltraPro Short QQQ", True),
    ("SDS", "ProShares UltraShort S&P500", True),
    ("SOXL", "Direxion Daily Semiconductor Bull 3X Shares", True),
    ("NVDL", "GraniteShares 2x Long NVDA Daily ETF", True),
    ("TBF", "ProShares Short 20+ Year Treasury", True),
    ("SJB", "ProShares Short High Yield", True),
    ("DGZ", "DB Gold Short ETN due February 15, 2038", True),
])
def test_other_securities_are_left_out(symbol, name, etf):
    assert listing.exclusion(symbol, name, etf)


def directory(monkeypatch, nasdaq: list[str], other: list[str]):
    monkeypatch.setattr(listing, "MIN_ROWS", {f: 1 for f in listing.FILES})
    head = {
        "nasdaqlisted.txt": "Symbol|Security Name|Market Category|Test Issue|Financial Status|"
                            "Round Lot Size|ETF|NextShares",
        "otherlisted.txt": "ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|"
                           "Test Issue|NASDAQ Symbol",
    }
    body = {"nasdaqlisted.txt": nasdaq, "otherlisted.txt": other}

    def get(url: str) -> str:
        name = url.rsplit("/", 1)[1]
        return "\r\n".join([head[name], *body[name], FOOTER])
    return get


def test_listing_is_parsed_saved_and_reused(tmp_path, monkeypatch):
    get = directory(
        monkeypatch,
        ["AAPL|Apple Inc. - Common Stock|Q|N|N|100|N|N",
         "ZZZT|Test Co|Q|Y|N|100|N|N",
         "BUST|Bankrupt Co - Common Stock|Q|N|Q|100|N|N"],
        ['NA|Nano Labs "A" Shares|N|NA|N|100|N|NA', "SPY|SPDR S&P 500 ETF Trust|P|SPY|Y|100|N|SPY"])
    got, day = listing.todays_listing(tmp_path, SESSION, get)
    assert (day, list(got["symbol"])) == (SESSION, ["AAPL", "NA", "SPY"])

    def down(url: str) -> str:
        raise requests.ConnectionError("offline")

    later, day = listing.todays_listing(tmp_path, SESSION + timedelta(days=3), down)
    assert day == SESSION and list(later["symbol"]) == ["AAPL", "NA", "SPY"]
    assert list(later["excluded"]) == ["", "", ""]
    with pytest.raises(listing.ListingError):
        listing.todays_listing(tmp_path, SESSION + timedelta(days=30), down)


def test_truncated_directory_file_is_refused():
    with pytest.raises(listing.ListingError, match="incomplete"):
        listing.parse("Symbol|Security Name|Test Issue|ETF\nAAPL|Apple|N|N", "nasdaqlisted.txt")
    with pytest.raises(listing.ListingError, match="rows"):
        listing.parse("Symbol|Security Name|Test Issue|ETF\nAAPL|Apple|N|N\n" + FOOTER,
                      "nasdaqlisted.txt")


# ── bars ─────────────────────────────────────────────────────


def test_first_run_then_only_the_last_days(tmp_path):
    vendor = Vendor({"AAA": bars()})
    up = updater(tmp_path, vendor)
    assert up.run(["AAA"], date(2026, 12, 18)).fetched == 1
    assert up.run(["AAA"], SESSION).fetched == 1
    assert vendor.calls[1][1] == date(2026, 12, 8)          # ten days before the cached end
    assert up.store.read("AAA").index[-1] == pd.Timestamp(SESSION)


def test_a_split_refetches_the_whole_history(tmp_path):
    vendor = Vendor({"AAA": bars(price=100)})
    up = updater(tmp_path, vendor)
    up.run(["AAA"], date(2026, 12, 18))
    vendor.data["AAA"] = bars(price=50)                     # two for one
    up.run(["AAA"], SESSION)
    close = up.store.read("AAA")["close"]
    assert close.max() < 51 and len(vendor.calls) == 3
    assert merged(bars(price=100), bars(price=50)) is None


def test_today_is_not_taken_before_the_session(tmp_path):
    assert normalise(bars(), date(2026, 12, 18)).index[-1] == pd.Timestamp("2026-12-18")
    with pytest.raises(NoDataError):
        normalise(pd.DataFrame(), SESSION)


def test_windows_device_names_are_safe_file_names(tmp_path):
    store = BarStore(tmp_path)
    store.write("CON", bars(days=3))
    assert store.path("CON").name == "s-CON.parquet" and len(store.read("CON")) == 3


def test_rate_limit_backs_off_stops_and_cools_down(tmp_path):
    waits: list[float] = []
    vendor = Vendor({"AAA": bars(), "CCC": bars()}, fail={"BBB": BlockedError("429")})
    up = updater(tmp_path, vendor, sleep=waits.append)
    first = up.run(["AAA", "BBB", "CCC"], SESSION)
    assert first.stopped.startswith("rate limited") and first.fetched == 1
    assert [w for w in waits if w >= 30] and max(waits) >= 120

    calls = len(vendor.calls)
    assert "cooling down" in up.run(["AAA", "BBB", "CCC"], SESSION).stopped
    assert len(vendor.calls) == calls                       # not one request

    vendor.fail.clear()
    vendor.data["BBB"] = bars()
    later = updater(tmp_path, vendor, now=lambda: AFTER_CLOSE + timedelta(hours=2))
    result = later.run(["AAA", "BBB", "CCC"], SESSION)
    assert result.complete and (result.fetched, result.skipped) == (2, 1)


def test_a_run_of_no_data_is_an_outage_not_an_answer(tmp_path):
    symbols = [f"S{i}" for i in range(10)]
    up = updater(tmp_path, Vendor({}), max_failures_in_a_row=5)
    result = up.run(symbols, SESSION)
    assert result.stopped == "5 failures in a row"
    assert json.loads(up.state_path.read_text(encoding="utf-8"))["done"] == []


def test_time_limit_leaves_the_rest_for_next_time(tmp_path):
    up = updater(tmp_path, Vendor({"AAA": bars()}))
    assert "time limit" in up.run(["AAA"], SESSION, deadline=AFTER_CLOSE).stopped


@pytest.mark.parametrize("error,expected", [
    ("Too Many Requests. Rate limited.", BlockedError),
    ("$X: possibly delisted; no price data found (Yahoo status_code = 999)", BlockedError),
    ("$X: possibly delisted; no timezone found", None),
])
def test_yahoo_errors_are_told_apart(monkeypatch, error, expected):
    yf = pytest.importorskip("yfinance")
    from yfinance.exceptions import YFTickerMissingError

    class Ticker:
        def __init__(self, symbol: str) -> None:
            pass

        def history(self, **kw):
            exc = YFTickerMissingError("X", "x")
            exc.args = (error,)
            raise exc

    monkeypatch.setattr(yf, "Ticker", Ticker)
    with pytest.raises(expected or NoDataError):
        yahoo_fetch("X", SESSION, SESSION)


# ── filters and shortlist ────────────────────────────────────


def test_last_completed_session_waits_for_the_close_and_skips_holidays():
    assert scan.last_completed_session(datetime(2026, 12, 21, 21, 15, tzinfo=UTC)) == "2026-12-18"
    assert scan.last_completed_session(AFTER_CLOSE) == "2026-12-21"
    assert scan.last_completed_session(datetime(2026, 12, 25, 23, 0, tzinfo=UTC)) == "2026-12-24"


def test_filters_rank_and_dated_shortlist(tmp_path):
    frames = {
        "BIG": bars(volume=9e6), "MID": bars(volume=1e6), "BRK-B": bars(volume=2e6),
        "PENNY": bars(price=2), "THIN": bars(volume=100), "NEW": bars(days=100),
        "CASH": bars(wobble=0.0001), "WILD": bars(wobble=0.2), "HALT": bars(end=date(2026, 12, 1)),
    }
    listed = table(*[s.replace("-", ".") for s in frames])
    up = updater(tmp_path, Vendor(frames))
    result = up.run(list(frames), SESSION)
    filters = scan.Filters(min_coverage=0.8)
    doc = scan.evaluate(listed, tmp_path, "2026-12-21", result, filters)
    assert doc["status"] == "ok" and doc["fresh"] == 8
    assert [r["symbol"] for r in doc["shortlist"]] == ["BIG", "BRK-B", "MID"]

    assert scan.save(doc, tmp_path).name == "2026-12-21.json"
    assert scan.load_shortlist(tmp_path, AFTER_CLOSE) == ["BIG", "BRK-B", "MID"]
    next_day = AFTER_CLOSE + timedelta(days=1)
    assert scan.load_shortlist(tmp_path, next_day) == []            # stale
    assert scan.load_shortlist(tmp_path / "nowhere", AFTER_CLOSE) == []


@pytest.mark.parametrize("fail,reason", [
    ({"BBB": RuntimeError("boom")}, "only 50%"),
    ({"BBB": BlockedError("429")}, "unfinished"),
])
def test_partial_data_shortlists_nothing(tmp_path, fail, reason):
    up = updater(tmp_path, Vendor({"AAA": bars()}, fail=fail))
    result = up.run(["AAA", "BBB"], SESSION)
    doc = scan.evaluate(table("AAA", "BBB"), tmp_path, "2026-12-21", result)
    assert doc["status"] == "no_entries" and reason in doc["reason"] and doc["shortlist"] == []
    scan.save(doc, tmp_path)
    assert scan.load_shortlist(tmp_path, AFTER_CLOSE) == []


def test_command_line_end_to_end(tmp_path, monkeypatch):
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "scripts" / "market_scan.py"
    spec = importlib.util.spec_from_file_location("market_scan", path)
    cli_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli_module)

    session = date.fromisoformat(scan.last_completed_session(datetime.now(UTC)))
    monkeypatch.setattr(listing, "todays_listing", lambda root, today, fallback=None: (table("AAA"), today))
    monkeypatch.delenv("ALPACA_API_KEY", raising=False)
    monkeypatch.setattr(cli_module, "Updater", lambda root: Updater(
        root, fetch=Vendor({"AAA": bars(end=session)}), sleep=lambda _: None))
    out = CliRunner().invoke(cli_module.cli, ["--dir", str(tmp_path), "run"])
    assert out.exit_code == 0, out.output
    assert "AAA" in CliRunner().invoke(cli_module.cli, ["--dir", str(tmp_path), "show"]).output
