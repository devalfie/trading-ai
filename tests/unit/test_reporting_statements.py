"""Statements, exports, retention and the report CLI, on a seeded database."""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest
from click.testing import CliRunner
from sqlalchemy import func, insert, select

from trading_ai.cli.reports import export, gains, retention, statement
from trading_ai.engine.activity import Activity
from trading_ai.funding import schema as fs
from trading_ai.reporting import periods, render
from trading_ai.reporting.exports import iter_export
from trading_ai.reporting.statements import available_months, build_statement
from trading_ai.storage import TradingStore
from trading_ai.storage import schema as s
from trading_ai.storage.events import EventStore
from trading_ai.storage.retention import RetentionPolicy, prune, verify_events

BOOK = "alpaca:ACC1"


def ts(day: str, hour: int = 15) -> datetime:
    return datetime.fromisoformat(day).replace(hour=hour, tzinfo=UTC)


@pytest.fixture
def store(tmp_path):
    st = TradingStore(f"sqlite:///{tmp_path / 'r.db'}")
    yield st
    st.dispose()


def _order(conn, oid, side, qty, price, at, mode="live", book=BOOK, sym="AAPL"):
    conn.execute(insert(s.orders).values(
        order_id=oid, run_id="r1", book=book, broker="alpaca", mode=mode, symbol=sym, side=side,
        order_type="market", quantity=qty, status="filled", filled_qty=qty, filled_price=price,
        created_at=at, updated_at=at))


def _fill(conn, oid, side, qty, price, at, comm=0.0, book=BOOK, sym="AAPL"):
    conn.execute(insert(s.fills).values(
        fill_id=f"{oid}-f", order_id=oid, run_id="r1", book=book, broker="alpaca", symbol=sym,
        side=side, quantity=qty, price=price, commission=comm, timestamp=at))


def _snap(conn, at, cash, equity, unreal=0.0, book=BOOK):
    conn.execute(insert(s.balance_snapshots).values(
        run_id="r1", book=book, broker="alpaca", timestamp=at, cash=cash, equity=equity,
        unrealised_pnl=unreal, currency="USD", open_positions=0))


def _transfer(conn, tid, direction, cents_, status, created, updated):
    conn.execute(insert(fs.transfers).values(
        transfer_id=tid, direction=direction, amount_cents=cents_, currency="USD",
        bank_account_id="b1", status=status, idempotency_key=tid, provider="manual",
        requested_via="cli", created_at=created, updated_at=updated, book=BOOK))


@pytest.fixture
def seeded(store):
    """November 2026: start 10,000; deposit 1,000; buy 10 AAPL @100, sell @110 (fees 1+1);
    buy 5 MSFT @200 still open at month end, up 50."""
    fs.metadata.create_all(store.engine)
    with store.engine.begin() as conn:
        _snap(conn, ts("2026-10-31", 20), 10_000.0, 10_000.0)
        _transfer(conn, "t1", "deposit", 100_000, "settled", ts("2026-11-02"), ts("2026-11-04"))
        _transfer(conn, "t2", "withdrawal", 5_000, "failed", ts("2026-11-05"), ts("2026-11-06"))
        _transfer(conn, "t3", "deposit", 20_000, "settled", ts("2026-11-29"), ts("2026-12-02"))
        _order(conn, "o1", "buy", 10, 100.0, ts("2026-11-10"))
        _fill(conn, "o1", "buy", 10, 100.0, ts("2026-11-10"), 1.0)
        _order(conn, "o2", "sell", 10, 110.0, ts("2026-11-12"))
        _fill(conn, "o2", "sell", 10, 110.0, ts("2026-11-12"), 1.0)
        conn.execute(insert(s.trades).values(
            trade_id="tr1", run_id="r1", book=BOOK, broker="alpaca", mode="live", symbol="AAPL",
            side="buy", quantity=10, entry_price=100.0, exit_price=110.0,
            entry_time=ts("2026-11-10"), exit_time=ts("2026-11-12"), commission=2.0,
            gross_pnl=100.0, net_pnl=98.0))
        _order(conn, "o3", "buy", 5, 200.0, ts("2026-11-20"), sym="MSFT")
        _fill(conn, "o3", "buy", 5, 200.0, ts("2026-11-20"), 0.0, sym="MSFT")
        _snap(conn, ts("2026-11-15"), 11_098.0, 11_098.0)
        # 10,000 + 1,000 deposit + 98 realised + 50 unrealised
        _snap(conn, ts("2026-11-30", 21), 10_098.0, 11_148.0, unreal=50.0)
        _snap(conn, ts("2026-12-01"), 10_098.0, 11_150.0, unreal=52.0)
        # a paper fill that must not appear in tax reports
        _order(conn, "p1", "sell", 1, 1.0, ts("2026-11-12"), mode="paper", book="paper:x")
        _fill(conn, "p1", "sell", 1, 1.0, ts("2026-11-12"), book="paper:x")
    return store


class TestStatement:
    def test_reconciles_to_the_cent(self, seeded):
        st = build_statement(seeded.engine, BOOK, periods.month("2026-11"))
        assert st.opening_equity == D("10000") and st.closing_equity == D("11148")
        assert st.deposits == D("1000") and st.withdrawals == 0    # failed + December deposit excluded
        assert st.realised_net == D("98") and st.fees == D("2")
        assert st.unrealised_change == D("50")
        assert st.unexplained == 0 and st.reconciles and st.warnings == []
        assert st.trade_count == 1 and st.wins == 1
        assert [(p.symbol, p.quantity) for p in st.positions] == [("MSFT", D("5"))]

    def test_missing_data_is_reported_not_hidden(self, seeded):
        st = build_statement(seeded.engine, BOOK, periods.month("2026-11"), include_funding=False)
        assert st.unexplained == D("1000") and not st.reconciles
        assert any("Unexplained difference" in w for w in st.warnings)

    def test_empty_book(self, seeded):
        st = build_statement(seeded.engine, "nope", periods.month("2026-11"))
        assert st.opening_equity is None and st.unexplained is None
        assert render.statement_csv(st)     # still renders

    def test_csv_and_html(self, seeded):
        st = build_statement(seeded.engine, BOOK, periods.month("2026-11"))
        rows = list(csv.reader(io.StringIO(render.statement_csv(st))))
        summary = {r[0]: r[1] for r in rows if len(r) == 2}
        assert summary["Opening equity"] == "10000.00"
        assert summary["Closing equity"] == "11148.00"
        assert summary["Reconciles to the cent"] == "yes"
        html = render.statement_html(st)
        assert "<script" not in html and "not tax or financial advice" in html

    def test_available_months(self, seeded):
        assert [p.label for p in available_months(seeded.engine, BOOK)] == ["2026-12", "2026-11", "2026-10"]


class TestCsvSafety:
    def test_formula_cells_are_neutralised(self):
        assert render.cell("=HYPERLINK(1)") == "'=HYPERLINK(1)"
        assert render.cell(D("-5")) == "-5.00"
        assert render.cell("AAPL") == "AAPL"


class TestExports:
    def test_fills_csv_window_and_book(self, seeded):
        text = "".join(iter_export(seeded.engine, "fills", ts("2026-11-11", 0), ts("2026-12-01", 0),
                                   book=BOOK))
        rows = list(csv.DictReader(io.StringIO(text)))
        assert [r["order_id"] for r in rows] == ["o2", "o3"]

    def test_transfers_jsonl_has_no_secrets(self, seeded):
        lines = list(iter_export(seeded.engine, "transfers", fmt="jsonl"))
        first = json.loads(lines[0])
        assert len(lines) == 3 and "challenge_hash" not in first and "idempotency_key" not in first

    def test_missing_table_exports_header_only(self, store):
        assert "".join(iter_export(store.engine, "audit")).startswith("id,at,actor")

    def test_unknown_kind(self, store):
        with pytest.raises(ValueError):
            list(iter_export(store.engine, "secrets"))


class TestRetention:
    def test_snapshots_thinned_to_daily(self, store):
        now = ts("2027-06-01")
        with store.engine.begin() as conn:
            for d in range(3):                         # old: 3 days x 4 snapshots
                for h in range(4):
                    _snap(conn, ts("2027-01-01", 10 + h) + timedelta(days=d), 1.0, 100.0 + h)
            for h in range(4):                         # recent: untouched
                _snap(conn, ts("2027-05-30", 10 + h), 1.0, 1.0)
        dry = prune(store.engine, RetentionPolicy(90, 0), now=now)
        assert dry.total == 9
        with store.engine.connect() as conn:
            assert conn.execute(select(func.count()).select_from(s.balance_snapshots)).scalar() == 16
        done = prune(store.engine, RetentionPolicy(90, 0), dry_run=False, now=now)
        assert done.total == 9
        with store.engine.connect() as conn:
            kept = conn.execute(select(s.balance_snapshots.c.equity)
                                .where(s.balance_snapshots.c.timestamp < ts("2027-02-01"))).scalars().all()
        assert kept == [103.0, 103.0, 103.0]          # each day's last value
        assert prune(store.engine, RetentionPolicy(90, 0), dry_run=False, now=now).total == 0

    def test_events_prefix_pruned_chain_still_verifies(self, store):
        es = EventStore(store.engine, BOOK)
        base = ts("2026-01-01")
        for i in range(6):
            level = "warning" if i == 1 else "info"
            es.append(Activity(1000 + i, base + timedelta(days=i * 60), "order", level, f"m{i}", None, {}))
        now = base + timedelta(days=400)               # cutoff = day 220: rows 0..3 go
        report = prune(store.engine, RetentionPolicy(0, 180), dry_run=False, now=now)
        (item,) = report.items
        assert item.rows_removed == 4 and item.detail["archived"] == 1
        rep = verify_events(store.engine, BOOK)
        assert rep.ok and rep.checked == 2
        es.append(Activity(2000, now, "order", "info", "after prune", None, {}))
        assert verify_events(store.engine, BOOK).ok
        assert not es.verify().ok                      # the plain verifier needs the checkpoint

    def test_policy_from_env(self):
        assert RetentionPolicy.from_env({}) == RetentionPolicy(90, 180)
        assert RetentionPolicy.from_env({"TRADING_RETENTION_SNAPSHOT_DAYS": "0"}).snapshot_days == 0
        with pytest.raises(ValueError):
            RetentionPolicy.from_env({"TRADING_RETENTION_EVENTS_DAYS": "-1"})


class TestCli:
    def test_statement_csv(self, seeded):
        res = CliRunner().invoke(statement, ["--month", "2026-11", "--book", BOOK, "--format", "csv",
                                             "--db", seeded.url])
        assert res.exit_code == 0, res.output
        assert "Closing equity,11148.00" in res.output

    def test_statement_needs_one_period(self, seeded):
        res = CliRunner().invoke(statement, ["--db", seeded.url])
        assert res.exit_code == 2

    def test_gains_uk_ignores_paper(self, seeded):
        res = CliRunner().invoke(gains, ["--tax-year", "2026-27", "--fx-rate", "1.25", "--format", "csv",
                                         "--db", seeded.url])
        assert res.exit_code == 0, res.output
        assert "Number of disposals,1" in res.output
        assert "Net gain or loss,78.40" in res.output   # (1099 - 1001) / 1.25

    def test_export_to_file(self, seeded, tmp_path):
        out = tmp_path / "x" / "trades.csv"
        res = CliRunner().invoke(export, ["trades", "--out", str(out), "--db", seeded.url])
        assert res.exit_code == 0, res.output
        assert out.read_text().count("\n") == 2

    def test_retention_dry_run(self, seeded):
        res = CliRunner().invoke(retention, ["prune", "--db", seeded.url])
        assert res.exit_code == 0, res.output
