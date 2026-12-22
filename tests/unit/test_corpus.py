"""Price corpus: cleaning, ticker identity, no-hindsight universes, the vault lock."""

from __future__ import annotations

import gzip
import hashlib
import json

import click
import numpy as np
import pandas as pd
import pytest

from trading_ai.research.data import alpaca, build, loader
from trading_ai.research.data.loader import (
    CorpusError,
    CorpusMissingError,
    VaultLockedError,
    load,
    load_vault,
    universe,
)

COLS = ["date", "action", "ticker", "company", "reason", "related"]


def frame(n: int = 400, start: str = "2006-01-02", price: float = 10.0,
          volume: float = 1e6) -> pd.DataFrame:
    idx = pd.bdate_range(start, periods=n)
    close = price * (1 + 0.01 * np.sin(np.arange(n)))
    return pd.DataFrame({"open": close, "high": close * 1.01, "low": close * 0.99,
                         "close": close, "volume": volume}, index=idx)


def changes(*rows: tuple[str, ...]) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=COLS)


RENAMES = changes(
    ("2005-11-21", "remove", "T", "AT&T Corp.", "acquired", "AMZN"),
    ("2005-12-01", "add", "T", "AT&T Inc.", "rename", "SBC"),
    ("2005-12-01", "remove", "SBC", "SBC Communications", "rename", "T"),
    ("2008-09-17", "remove", "LEH", "Lehman Brothers", "bankruptcy", "HRS"),
    ("2008-09-30", "remove", "WM", "Washington Mutual", "bankruptcy", "APH"),
    ("2009-08-05", "add", "WM", "Waste Management", "rename", "WMI"),
    ("2009-08-05", "remove", "WMI", "Waste Management", "rename", "WM"),
)


@pytest.fixture
def corpus(tmp_path, monkeypatch):
    """A tiny corpus: BIG and SMALL are members, LATE joins later, GONE has no prices."""
    late = frame(volume=9e9)
    surge = frame()
    surge.loc[surge.index[300]:, "volume"] = 5e9       # SMALL gets busy only after the date
    files = {
        "dev.csv.gz": build.encode({"BIG": frame(volume=5e6), "SMALL": surge, "LATE": late,
                                    "NEW": frame(100, "2007-01-01")}),
        "vault.csv.gz": build.encode({"BIG": frame(20, "2023-01-02")}),
        "membership.csv": (
            b"group,member,company,start,end,symbol\n"
            b"dev,BIG,Big,1996-01-02,,BIG\n"
            b"dev,OLD,Small,1996-01-02,2007-06-01,SMALL\n"
            b"dev,LATE,Late,2007-03-01,,LATE\n"
            b"dev,NEW,New,1996-01-02,,NEW\n"
            b"dev,GONE,Gone,1996-01-02,,\n"),
    }
    data = tmp_path / "data"
    data.mkdir()
    for name, blob in files.items():
        (data / name).write_bytes(blob)
    man = tmp_path / "manifest.json"
    man.write_text(json.dumps({
        "files": {n: {"sha256": hashlib.sha256(b).hexdigest()} for n, b in files.items()},
        "groups": {"dev": {"file": "dev.csv.gz", "vault": False, "stocks": True},
                   "vault_dev": {"file": "vault.csv.gz", "vault": True, "stocks": True}}}))
    monkeypatch.setattr(loader, "MANIFEST", man)
    monkeypatch.setenv("TRADING_CORPUS_DIR", str(data))
    for cached in (loader._manifest, loader._table, loader._membership):
        cached.cache_clear()
    yield data
    for cached in (loader._manifest, loader._table, loader._membership):
        cached.cache_clear()


def test_load_returns_engine_ready_bars(corpus):
    df = load("dev", ["BIG"])["BIG"]
    assert list(df.columns) == ["open", "high", "low", "close", "volume"]
    assert str(df.index.tz) == "UTC" and df.index.is_monotonic_increasing


def test_load_hands_out_copies(corpus):
    load("dev")["BIG"].loc[:, "close"] = -1
    assert (load("dev")["BIG"]["close"] > 0).all()


def test_tampered_file_is_refused(corpus):
    (corpus / "dev.csv.gz").write_bytes(gzip.compress(b"symbol,date\n"))
    with pytest.raises(CorpusError, match="checksum"):
        load("dev")


def test_missing_file_and_unknown_names(corpus):
    with pytest.raises(CorpusError, match="no group"):
        load("nope")
    with pytest.raises(CorpusError, match="no prices"):
        load("dev", ["ZZZ"])
    (corpus / "dev.csv.gz").unlink()
    loader._table.cache_clear()
    with pytest.raises(CorpusMissingError):
        load("dev")


def test_universe_ignores_everything_after_the_date(corpus):
    u = universe("dev", "2007-01-31", 1)
    assert u.symbols == ("BIG",)                    # SMALL's surge is still in the future
    assert u.members == 4 and u.eligible == 2       # LATE is not a member yet
    assert u.missing == ("GONE", "NEW")             # no prices; under a year of history
    assert u.coverage == 0.5


def test_universe_uses_the_ticker_in_the_price_file(corpus):
    assert "SMALL" in universe("dev", "2007-01-31").symbols
    assert "SMALL" not in universe("dev", "2007-06-01").symbols    # left that morning


def test_random_universe_is_repeatable(corpus):
    a = universe("dev", "2007-04-02", 2, method="random", seed=3)
    assert a == universe("dev", "2007-04-02", 2, method="random", seed=3)
    with pytest.raises(CorpusError):
        universe("dev", "2007-04-02", method="best")


def test_vault_is_locked_and_logs_before_reading(corpus, tmp_path):
    with pytest.raises(VaultLockedError):
        load("vault_dev")
    with pytest.raises(CorpusError):
        universe("vault_dev", "2023-01-10")
    log = tmp_path / "log.md"
    with pytest.raises(CorpusError):
        load_vault("vault_dev", who=" ", change="x", log=log)
    assert not log.exists()
    (corpus / "vault.csv.gz").unlink()
    with pytest.raises(CorpusMissingError):
        load_vault("vault_dev", who="me", change="a | b", log=log)
    assert "| me | VAULT vault_dev | a / b |" in log.read_text()


def test_clean_adjusts_and_trims():
    raw = pd.DataFrame({
        "Date": ["2010-01-04", "2010-01-05", "2010-01-06", "2010-01-07", "2010-01-08"],
        "Open": [10, 10, "nan", 6, 6], "High": [11, 11, 11, 6, 6], "Low": [9, 9, 9, 6, 6],
        "Close": [10, 10.5, 10, 6, 6], "Volume": [100, 100, 100, 200, 0],
        "Adj Close": [5, 5.25, 5, 6, 6]})
    df = build.clean(raw)
    assert [d.day for d in df.index] == [4, 5, 7]    # bad row and dead tail are gone
    assert df["close"].iloc[0] == 5 and df["volume"].iloc[0] == 200


def test_resolve_follows_renames():
    assert build.resolve("WMI", "1998-07-17", "2012-09-12", RENAMES)[0] == "WM"
    assert build.resolve("WMI", "1998-07-17", "2009-01-01", RENAMES)[0] == "WMI"


def test_membership_never_confuses_two_companies(tmp_path):
    iv = pd.DataFrame([
        ("T", "AT&T Corp.", "1996-01-02", "2005-11-21"),
        ("T", "AT&T Inc.", "2005-12-01", ""),
        ("SBC", "SBC Communications", "1996-01-02", "2005-12-01"),
        ("WM", "Washington Mutual", "1998-12-09", "2008-09-30"),
        ("WMI", "Waste Management", "1998-07-17", "2009-08-05"),
        ("LEH", "Lehman Brothers", "1998-01-12", "2008-09-17"),
    ], columns=["ticker", "company", "start_date", "end_date"])
    g = build.Group("g", "qstk", "2005-01-03", "2012-09-12", True)
    lehmq = build.price_path(tmp_path, "qstk", "LEHMQ")
    lehmq.parent.mkdir(parents=True)
    lehmq.touch()
    rows, stops = build.membership(tmp_path, g, RENAMES, iv, "2012-09-12")
    got = {(r["member"], r["company"]): r["symbol"] for r in rows}
    assert got[("T", "AT&T Corp.")] == "" and got[("T", "AT&T Inc.")] == "T"
    assert got[("SBC", "SBC Communications")] == "T"
    assert got[("WM", "Washington Mutual")] == ""
    assert got[("WMI", "Waste Management")] == "WM"
    assert got[("LEH", "Lehman Brothers")] == "LEHMQ"
    assert set(stops.values()) == {""}


def test_jump_needs_volume():
    df = frame(100)
    df.loc[df.index[50]:, ["open", "high", "low", "close"]] *= 2
    assert len(build.suspicious_jumps(df)) == 1
    df.loc[df.index[50], "volume"] = 1e8
    assert build.suspicious_jumps(df) == []


def test_encode_is_deterministic():
    f = {"A": frame(5), "B": frame(5)}
    assert build.encode(f) == build.encode(dict(reversed(f.items())))


def test_committed_manifest_keeps_the_vault_apart():
    doc = json.loads((build.MANIFEST).read_text())
    assert set(doc["sources"]) == {*build.SOURCES, "alpaca"}
    for name, g in doc["groups"].items():
        assert g["file"] in doc["files"]
        assert g["vault"] == name.startswith("vault_")
        assert (g["start"] >= doc["vault_start"]) == g["vault"]
        assert (g["end"] >= doc["vault_start"]) == g["vault"]


def bar(day: str, price: float = 10.0) -> dict:
    return {"t": f"{day}T05:00:00Z", "o": price, "h": price, "l": price, "c": price, "v": 100}


def test_alpaca_fetch_follows_pages_and_stays_in_range():
    seen = []

    def get(params):
        seen.append(params)
        if "page_token" not in params:
            return {"bars": {"A": [bar("2018-01-02")]}, "next_page_token": "x"}
        return {"bars": {"A": [bar("2018-01-03", 11)]}, "next_page_token": None}

    out = alpaca.fetch_bars(get, "2018-01-02", ["A"])
    assert len(out["A"]) == 2 and len(seen) == 2
    assert all(p["end"] == "2018-12-31" < build.VAULT_START for p in seen)
    with pytest.raises(click.ClickException, match="after"):
        alpaca.fetch_bars(lambda p: {"bars": {"A": [bar("2023-01-03")]}}, "2018-01-02", ["A"])


def test_alpaca_asks_for_each_ticker_as_of_when_it_was_a_member():
    iv = pd.DataFrame([("A", "A", "1996-01-02", ""), ("B", "B", "2018-06-18", ""),
                       ("OLD", "Old", "1996-01-02", "2017-05-01")],
                      columns=["ticker", "company", "start_date", "end_date"])
    rows = alpaca.members(iv)
    assert [r["member"] for r in rows] == ["A", "B"]
    asked = []

    def get(params):
        asked.append((params["symbols"], params["asof"]))
        return {"bars": {}}

    alpaca.collect(get, rows)
    assert asked == [("A", "2018-01-02"), ("B", "2018-06-18")]
    with pytest.raises(click.ClickException, match="two companies"):
        alpaca.collect(get, rows + rows[:1])
