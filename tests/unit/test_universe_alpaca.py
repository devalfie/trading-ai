"""The optional Alpaca source: a fake server, no keys, no network."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import pandas as pd
import pytest

from trading_ai.universe import alpaca, listing
from trading_ai.universe.bars import BarStore

SESSION = date(2026, 12, 21)
LATER = datetime(2026, 12, 22, 13, 0, tzinfo=UTC)


class Reply:
    def __init__(self, status: int, body: Any = None) -> None:
        self.status_code, self._body, self.text = status, body, str(body)

    def json(self) -> Any:
        return self._body


class Server:
    """Serves one bar a day for the known symbols, one symbol per page."""

    def __init__(self, known: set[str], status: int = 200) -> None:
        self.known, self.status = known, status
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, url: str, params: dict, headers: dict, timeout: float) -> Reply:
        self.calls.append((url, dict(params)))
        assert url in (alpaca.ASSETS_URL, alpaca.BARS_URL)
        if self.status != 200:
            return Reply(self.status, "no")
        asked = params["symbols"].split(",")
        if "BAD" in asked:
            return Reply(400, {"message": "invalid symbol: BAD"})
        have = [s for s in asked if s in self.known]
        page = int(params.get("page_token", 0))
        bars = {s: [{"t": f"2026-12-{d}T05:00:00Z", "o": 10, "h": 11, "l": 9, "c": 10, "v": 100}
                    for d in (18, 21)] for s in have[page:page + 1]}
        more = str(page + 1) if page + 1 < len(have) else None
        return Reply(200, {"bars": bars, "next_page_token": more})


def updater(tmp_path, server, **kw) -> alpaca.AlpacaUpdater:
    client = alpaca.Client("k", "s", get=server)
    return alpaca.AlpacaUpdater(tmp_path, client, sleep=lambda _: None, now=lambda: LATER, **kw)


def test_bars_are_paged_mapped_and_a_bad_symbol_does_not_sink_its_batch(tmp_path):
    server = Server({"AAA", "BRK.B", "CCC"})
    result = updater(tmp_path, server).run(["AAA", "BAD", "BRK-B", "CCC", "NONE"], SESSION)
    assert result.complete and (result.fetched, result.missing, result.failed) == (3, 2, 0)
    assert BarStore(tmp_path).read("BRK-B").index[-1] == pd.Timestamp(SESSION)
    params = server.calls[0][1]
    assert params["feed"] == "sip" and params["adjustment"] == "all"
    assert params["end"] == "2026-12-21T23:59:59Z"

    again = updater(tmp_path, server).run(["AAA", "BRK-B"], SESSION)
    assert again.skipped == 2


def test_recent_data_is_not_asked_for(tmp_path):
    server = Server({"AAA"})
    up = updater(tmp_path, server)
    up.now = lambda: datetime(2026, 12, 21, 21, 45, tzinfo=UTC)
    up.run(["AAA"], SESSION)
    assert server.calls[0][1]["end"] == "2026-12-21T21:29:00Z"


@pytest.mark.parametrize("status,reason", [(429, "rate limited"), (403, "batches failed")])
def test_refusals_stop_the_run(tmp_path, status, reason):
    server = Server(set(), status=status)
    result = updater(tmp_path, server, batch=1).run(["A", "B", "C", "D"], SESSION)
    assert reason in result.stopped and result.fetched == 0


def test_asset_list_stands_in_for_the_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(alpaca, "MIN_ASSETS", 1)
    assets = [
        {"symbol": "AAPL", "name": "Apple Inc.", "exchange": "NASDAQ", "tradable": True},
        {"symbol": "TQQQ", "name": "ProShares UltraPro QQQ", "exchange": "NASDAQ",
         "tradable": True},
        {"symbol": "GONE", "name": "Gone Inc.", "exchange": "NYSE", "tradable": False},
        {"symbol": "PINK", "name": "Pink Co.", "exchange": "OTC", "tradable": True},
    ]
    client = alpaca.Client("k", "s", get=lambda *a, **k: Reply(200, assets))

    def blocked(url: str) -> str:
        raise listing.ListingError("blocked")

    table, _ = listing.todays_listing(tmp_path, SESSION, blocked, fallback=client.listing)
    assert list(table["symbol"]) == ["AAPL", "TQQQ"]
    assert list(table["excluded"]) == ["", "leveraged or inverse"]


def test_keys_come_only_from_the_environment():
    assert alpaca.credentials({}) is None
    assert alpaca.credentials({"ALPACA_API_KEY": "a"}) is None
    assert alpaca.credentials({"ALPACA_API_KEY": "a", "ALPACA_SECRET_KEY": "b"}) == ("a", "b")
