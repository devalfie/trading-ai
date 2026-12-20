"""The whole stack on Postgres: trades, funding, controls, restart, then a DR drill."""

from __future__ import annotations

import importlib.util
import shutil
import sys
from collections import Counter
from pathlib import Path

import pytest

from tests.e2e.harness import PriceFeed, Stack, StackConfig, check_invariants
from trading_ai.core.models import SignalDirection
from trading_ai.observability.dbcheck import check_database
from trading_ai.observability.metrics import Registry, TradingMetrics, install_metrics

LONG, SHORT = SignalDirection.LONG, SignalDirection.SHORT
ROOT = Path(__file__).resolve().parents[2]


def _drill_module():  # type: ignore[no-untyped-def]
    name = "dr_drill_pg_under_test"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "dr_drill.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


def _trade_and_fund(url: str, tmp_path: Path) -> tuple[StackConfig, Counter[str]]:
    cfg = StackConfig(allow_short=True)
    feed = PriceFeed(["AAPL", "MSFT"], seed=7)
    controls: Counter[str] = Counter()
    s = Stack(url, cfg)
    try:
        s.generators["AAPL"].push(LONG, stop_pct=0.03, reward_risk=2.0)
        s.generators["MSFT"].push(SHORT, stop_pct=0.03, reward_risk=2.0)
        s.cycle(feed)
        assert not check_invariants(s, cfg.capital, controls)
        s.transfer("deposit", 2_500)
        s.cycle(feed, moves={"AAPL": 0.07})          # take-profit on AAPL
        s.pause()
        controls["control.pause"] += 1
        s.resume()
        controls["control.resume"] += 1
        s.transfer("withdrawal", 500)
        for _ in range(5):
            s.cycle(feed)
        problems = check_invariants(s, cfg.capital, controls)
        assert not problems, problems
    finally:
        s.stop()
    return cfg, controls


def test_full_flow_restart_and_invariants_on_postgres(pg_url: str, tmp_path: Path) -> None:
    cfg, controls = _trade_and_fund(pg_url, tmp_path)
    s = Stack(pg_url, cfg)                           # restart on the same database
    try:
        feed = PriceFeed(["AAPL", "MSFT"], seed=8)
        s.cycle(feed)
        problems = check_invariants(s, cfg.capital, controls)
        assert not problems, problems
        assert s.store.recent_orders(book=s.book), "orders should survive the restart"
        report = check_database(s.store.engine)
        assert report.ok, report.to_dict()
        assert report.counts["orders"] >= 2 and report.counts["audit_log"] >= 2
    finally:
        s.stop()


def test_metrics_scrape_on_live_stack(pg_url: str) -> None:
    s = Stack(pg_url, StackConfig())
    try:
        m = install_metrics(s.client.app, s.engine, metrics=TradingMetrics(Registry()), token="")
        feed = PriceFeed(["AAPL", "MSFT"], seed=3)
        s.generators["AAPL"].push(LONG, stop_pct=0.03, reward_risk=2.0)
        s.cycle(feed)
        s.engine.heartbeat(60)
        s.get("/api/v1/account")
        body = s.client.get("/metrics").text
        assert "trading_ai_engine_alive 1" in body
        assert 'trading_ai_orders_total{side="buy",status="filled"}' in body
        cycles = [ln for ln in body.splitlines() if ln.startswith("trading_ai_cycles_total ")]
        assert cycles and float(cycles[0].split()[1]) >= 1
        assert 'route="/api/v1/account",status="200"' in body
        assert m.activity.value(kind="order") >= 1
    finally:
        s.stop()


@pytest.mark.skipif(shutil.which("pg_dump") is None or shutil.which("pg_restore") is None,
                    reason="pg_dump/pg_restore not installed")
def test_dr_drill_on_postgres_backup(pg_url: str, pg_server, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    _trade_and_fund(pg_url, tmp_path)
    drill = _drill_module()
    bk = drill.bk
    bdir = tmp_path / "backups"
    path = bk.create_backup(bk.parse_database_url(pg_url), bdir)
    assert path.name.endswith(".pgdump")
    result = drill.run_drill(pg_url, bdir)
    assert result.ok, result.to_dict()
    assert result.counts["orders"] >= 2 and result.restore_seconds is not None
    # The scratch database was dropped again.
    from sqlalchemy import create_engine, text
    admin = create_engine(pg_server)
    try:
        with admin.connect() as conn:
            left = conn.execute(text(
                "SELECT count(*) FROM pg_database WHERE datname LIKE 'trading_ai_drill_%'"))
            assert left.scalar_one() == 0
    finally:
        admin.dispose()
