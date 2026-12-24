"""The first recorded day, from which the GitHub job continues the record."""

from __future__ import annotations

import shutil
from datetime import date
from pathlib import Path

from trading_ai.research.forward.recorder import load_records
from trading_ai.storage.chain import verify_audit_log
from trading_ai.storage.store import TradingStore

SEED = Path(__file__).resolve().parents[2] / "deploy" / "forward" / "seed.db"


def test_the_seed_opens_as_a_trading_database(tmp_path) -> None:
    copy = shutil.copy(SEED, tmp_path / "trading.db")       # as the laptop would use it
    store = TradingStore(f"sqlite:///{copy}")
    try:
        (row,) = load_records(store.engine)
        assert row.asof == date(2026, 12, 23) and row.gbpusd and row.uk_rate
        assert verify_audit_log(store.engine).ok
    finally:
        store.dispose()
