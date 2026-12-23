"""scripts/dr_drill.py: restore the newest backup into scratch and check it."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from click.testing import CliRunner
from sqlalchemy import delete

from trading_ai.funding.store import FundingStore
from trading_ai.notify.base import MemoryNotifier
from trading_ai.storage import TradingStore
from trading_ai.storage import schema as s

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "dr_drill.py"
_spec = importlib.util.spec_from_file_location("dr_drill_under_test", _PATH)
assert _spec and _spec.loader
drill = importlib.util.module_from_spec(_spec)
sys.modules["dr_drill_under_test"] = drill
_spec.loader.exec_module(drill)
bk = drill.bk


@pytest.fixture(autouse=True)
def _no_ntfy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRADING_NOTIFY_NTFY_TOPIC", raising=False)


@pytest.fixture
def live(tmp_path: Path) -> str:
    """A small live database with orders, fills, funding and audit rows."""
    url = f"sqlite:///{tmp_path / 'live.db'}"
    store = TradingStore(url)
    fstore = FundingStore(store.engine)
    fstore.audit("phone", "control.pause", "ok")
    now = datetime.now(UTC)
    with store.engine.begin() as conn:
        conn.execute(s.orders.insert().values(
            order_id="o1", client_id="tai-1", run_id="r", book="paper:main", broker="paper",
            mode="paper", symbol="AAPL", side="buy", order_type="market", quantity=2,
            filled_qty=2, status="filled", created_at=now, updated_at=now))
        conn.execute(s.fills.insert().values(
            fill_id="f1", order_id="o1", run_id="r", book="paper:main", broker="paper",
            symbol="AAPL", side="buy", quantity=2, price=100, timestamp=now))
    store.dispose()
    return url


def _backup(url: str, backup_dir: Path, when: datetime | None = None) -> Path:
    return bk.create_backup(bk.parse_database_url(url), backup_dir, now=when)


def test_drill_passes_and_leaves_live_untouched(live: str, tmp_path: Path) -> None:
    bdir = tmp_path / "backups"
    _backup(live, bdir)
    live_file = Path(live.removeprefix("sqlite:///"))
    before = live_file.read_bytes()
    result = drill.run_drill(live, bdir)
    assert result.ok, result.to_dict()
    names = [st.name for st in result.steps]
    assert names[:3] == ["backup fresh", "backup verified", "restored and opened"]
    assert {"audit chain", "funding ledger", "fills", "not ahead of live"} <= set(names)
    assert result.counts["orders"] == 1 and result.restore_seconds is not None
    assert result.newest_record_at is not None
    assert live_file.read_bytes() == before


def test_stale_backup_fails(live: str, tmp_path: Path) -> None:
    bdir = tmp_path / "backups"
    _backup(live, bdir, when=datetime.now(UTC) - timedelta(days=3))
    result = drill.run_drill(live, bdir, max_age_hours=26)
    assert not result.ok
    assert [st for st in result.steps if not st.ok][0].name == "backup fresh"


def test_damaged_backup_fails(live: str, tmp_path: Path) -> None:
    bdir = tmp_path / "backups"
    path = _backup(live, bdir)
    data = bytearray(path.read_bytes())
    data[-5] ^= 0xFF
    path.write_bytes(bytes(data))
    result = drill.run_drill(live, bdir)
    assert not result.ok
    assert any(st.name == "backup verified" and not st.ok for st in result.steps)


def test_no_backups_fails(live: str, tmp_path: Path) -> None:
    result = drill.run_drill(live, tmp_path / "empty")
    assert not result.ok and result.steps[0].name == "backup found"


def test_backup_ahead_of_live_fails(live: str, tmp_path: Path) -> None:
    bdir = tmp_path / "backups"
    _backup(live, bdir)
    store = TradingStore(live)
    with store.engine.begin() as conn:      # live lost rows after the backup
        conn.execute(delete(s.fills))
        conn.execute(delete(s.orders))
    store.dispose()
    result = drill.run_drill(live, bdir)
    bad = {st.name: st.detail for st in result.steps if not st.ok}
    assert "not ahead of live" in bad and "orders" in bad["not ahead of live"]


def test_missing_live_sqlite_is_not_created(live: str, tmp_path: Path) -> None:
    bdir = tmp_path / "backups"
    _backup(live, bdir)
    ghost = tmp_path / "gone.db"
    result = drill.run_drill(f"sqlite:///{ghost}", bdir)
    assert result.ok
    assert not ghost.exists()
    assert "skipped" in [st for st in result.steps if st.name == "not ahead of live"][0].detail


def test_result_files_and_metrics(live: str, tmp_path: Path) -> None:
    from trading_ai.observability.metrics import Registry, backup_collector
    bdir = tmp_path / "backups"
    _backup(live, bdir)
    result = drill.run_drill(live, bdir)
    path = drill.write_result(result, bdir)
    last = json.loads((bdir / "drills" / "last.json").read_text())
    assert json.loads(path.read_text()) == last and last["ok"] is True
    r = Registry()
    r.add_collector("b", backup_collector(bdir))
    assert "trading_ai_dr_drill_success 1" in r.render()


def test_notify_messages(live: str, tmp_path: Path) -> None:
    bdir = tmp_path / "backups"
    _backup(live, bdir)
    sink = MemoryNotifier()
    ok = drill.run_drill(live, bdir)
    assert drill.notify(ok, sink.send)
    bad = drill.run_drill(live, tmp_path / "none")
    drill.notify(bad, sink.send)
    good_alert, bad_alert = sink.alerts
    assert good_alert.title == "DR drill passed" and good_alert.priority == "low"
    assert "checks OK" in good_alert.message
    assert bad_alert.title == "DR drill FAILED" and bad_alert.priority == "high"
    assert "backup found" in bad_alert.message
    assert drill.notify(ok) is False    # no ntfy topic configured


def test_monthly_schedule() -> None:
    now = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
    assert drill.seconds_until_monthly(1, "03:30", now) == \
        (datetime(2027, 1, 1, 3, 30, tzinfo=UTC) - now).total_seconds()
    assert drill.seconds_until_monthly(20, "11:00", now) == 3600
    assert drill.seconds_until_monthly(20, "09:00", now) == \
        (datetime(2027, 1, 20, 9, 0, tzinfo=UTC) - now).total_seconds()
    with pytest.raises(ValueError):
        drill.seconds_until_monthly(31, "03:30", now)


def test_main_exit_codes(live: str, tmp_path: Path) -> None:
    bdir = tmp_path / "backups"
    assert drill.main(["--db", live, "--dir", str(bdir), "--no-notify", "run"]) == 1
    _backup(live, bdir)
    assert drill.main(["--db", live, "--dir", str(bdir), "--no-notify", "run"]) == 0


def test_cli_db_commands(live: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from trading_ai.cli.db import db
    runner = CliRunner()
    r = runner.invoke(db, ["status", "--db", live, "--json"])
    assert r.exit_code == 0, r.output
    data = json.loads(r.output)
    assert data["counts"]["orders"] == 1 and data["schema_version"] == data["code_schema_version"]
    r = runner.invoke(db, ["check", "--db", live, "--json"])
    assert r.exit_code == 0 and json.loads(r.output)["ok"] is True
    bdir = tmp_path / "backups"
    _backup(live, bdir)
    monkeypatch.chdir(Path(__file__).resolve().parents[2])
    r = runner.invoke(db, ["drill", "--db", live, "--dir", str(bdir), "--no-notify"])
    assert r.exit_code == 0, r.output
    r = runner.invoke(db, ["drill", "--db", live, "--dir", str(tmp_path / "x"), "--no-notify"])
    assert r.exit_code == 1


def test_cli_check_fails_on_broken_db(live: str) -> None:
    from trading_ai.cli.db import db
    store = TradingStore(live)
    with store.engine.begin() as conn:
        conn.execute(s.orders.update().values(client_id=None))
    store.dispose()
    r = CliRunner().invoke(db, ["check", "--db", live])
    assert r.exit_code == 1
    assert os.environ.get("TRADING_NOTIFY_NTFY_TOPIC") is None


def test_lost_interest_records_fail_the_drill(live: str, tmp_path: Path) -> None:
    store = TradingStore(live)
    store.record_income(run_id="r", book="paper:main", source="interest", amount=12.0)
    store.dispose()
    bdir = tmp_path / "backups"
    _backup(live, bdir)
    store = TradingStore(live)
    with store.engine.begin() as conn:      # live lost rows after the backup
        conn.execute(delete(s.income))
    store.dispose()
    result = drill.run_drill(live, bdir)
    bad = {st.name: st.detail for st in result.steps if not st.ok}
    assert "income" in bad.get("not ahead of live", "")
