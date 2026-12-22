"""Schema v7: exact money columns (storage/money.py)."""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.dialects import postgresql, sqlite

from trading_ai.storage import TradingStore
from trading_ai.storage import schema as s
from trading_ai.storage.money import (
    PG_BACKUP_ENV,
    Money,
    backup_before_v7,
    money_columns,
    money_sum,
    to_decimal,
)


def test_column_types_per_dialect() -> None:
    m = Money()
    assert str(m.load_dialect_impl(postgresql.dialect())) == "NUMERIC(20, 8)"
    assert "FLOAT" in str(m.load_dialect_impl(sqlite.dialect())).upper()
    cols = money_columns()
    assert "price" in cols["fills"] and "equity" in cols["balance_snapshots"]
    assert "net_pnl" in cols["trades"] and "quantity" in cols["positions"]


def test_values_are_rounded_on_the_way_in(tmp_path: Path) -> None:
    st = TradingStore(f"sqlite:///{tmp_path / 'm.db'}")
    st.record_balance(run_id="r", book="b", broker="paper", cash=0.1 + 0.2,
                      equity=100.00000000000001, unrealised_pnl=1 / 3)
    row = st.latest_balance("b")
    assert row is not None
    assert row["cash"] == 0.3 and row["equity"] == 100.0
    assert to_decimal(row["unrealised_pnl"]) == Decimal("0.33333333")
    st.dispose()


def test_money_sum_is_exact() -> None:
    total = 0.0
    for _ in range(10):
        total += 0.1
    assert total != 1.0
    assert money_sum([0.1] * 10) == Decimal("1")
    assert money_sum([None, 1.005, 2], quantum=Decimal("0.01")) == Decimal("3.00")


def _as_v6_with_drift(url: str) -> None:
    st = TradingStore(url)
    with st.engine.begin() as conn:
        conn.execute(text("INSERT INTO balance_snapshots (run_id, book, broker, timestamp, cash, "
                          "equity, currency, open_positions) VALUES ('r', 'b', 'paper', "
                          "'2026-12-20 00:00:00', 0.30000000000000004, 100.00000000000001, "
                          "'USD', 0)"))
        conn.execute(s.schema_info.update().values(value="6"))
    st.dispose()


def test_v7_rounds_existing_rows_and_backs_up_first(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    url = f"sqlite:///{db}"
    _as_v6_with_drift(url)
    st = TradingStore(url)
    with st.engine.connect() as conn:
        cash, equity = conn.execute(text("SELECT cash, equity FROM balance_snapshots")).one()
        version = conn.execute(s.schema_info.select()).mappings().one()["value"]
    assert (cash, equity) == (0.3, 100.0)
    assert version == str(s.SCHEMA_VERSION) and s.SCHEMA_VERSION >= 7
    backups = list(tmp_path.glob("old.db.pre-v7-*.bak"))
    assert len(backups) == 1
    if sys.platform != "win32":   # Windows has no POSIX modes; install.ps1 sets ACLs
        assert (backups[0].stat().st_mode & 0o077) == 0
    # the backup holds the data as it was before the upgrade
    raw = create_engine(f"sqlite:///{backups[0]}")
    with raw.connect() as conn:
        assert conn.execute(text("SELECT cash FROM balance_snapshots")).scalar() != 0.3
    raw.dispose()
    st.dispose()
    TradingStore(url).dispose()                       # reopen: no second backup
    assert len(list(tmp_path.glob("old.db.pre-v7-*.bak"))) == 1


def test_fresh_database_needs_no_backup(tmp_path: Path) -> None:
    TradingStore(f"sqlite:///{tmp_path / 'new.db'}").dispose()
    assert not list(tmp_path.glob("*.bak"))


def test_postgres_upgrade_needs_a_backup_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    eng = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))   # never connects
    monkeypatch.delenv(PG_BACKUP_ENV, raising=False)
    with pytest.raises(RuntimeError, match=PG_BACKUP_ENV):
        backup_before_v7(eng, 6)  # type: ignore[arg-type]
    monkeypatch.setenv(PG_BACKUP_ENV, "1")
    assert backup_before_v7(eng, 6) is None  # type: ignore[arg-type]
    assert backup_before_v7(eng, 7) is None  # type: ignore[arg-type]
