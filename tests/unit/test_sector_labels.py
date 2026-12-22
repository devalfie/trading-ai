"""The shipped sector labels: what the 30% sector ceiling counts against."""

from __future__ import annotations

from trading_ai.portfolio.constraints import DEFAULT_SECTORS_FILE, SectorMap
from trading_ai.risk import policy

INDEX_FILE = DEFAULT_SECTORS_FILE.with_name("sectors_sp500.yaml")


def test_index_members_are_labelled_and_the_hand_file_wins():
    assert policy.sector_of("NVDA") == "technology"
    assert policy.sector_of("DUK") == "utilities"            # only in the S&P file
    assert policy.sector_of("IBIT") == "crypto"              # only in the hand file
    assert policy.sector_of("BRK.B") == "financials"
    for symbol, sector in SectorMap.load().sectors.items():
        assert policy.sector_of(symbol) in (sector, None), symbol


def test_both_files_use_the_same_sector_names():
    index, hand = SectorMap.load(INDEX_FILE).sectors, SectorMap.load().sectors
    assert len(index) > 500
    assert set(index.values()) - set(hand.values()) == {"materials", "real_estate", "utilities"}


def test_an_unlabelled_stock_still_shares_the_unknown_allowance():
    assert policy.sector_of("ZZZZ") == "unknown"
    assert policy.sector_of("SPY") is None
