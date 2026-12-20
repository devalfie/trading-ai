"""Prometheus registry, text format, /metrics access rules and engine wiring."""

from __future__ import annotations

import json
import math
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from trading_ai.engine.activity import ActivityLog
from trading_ai.observability.metrics import (
    CONTENT_TYPE,
    Registry,
    Sample,
    TradingMetrics,
    allowed,
    attach_engine_metrics,
    backup_collector,
    engine_collector,
    install_metrics,
    metrics_token,
)

# One exposition line: name{labels} value
LINE = re.compile(r'^[a-zA-Z_:][a-zA-Z0-9_:]*(\{([a-zA-Z_][a-zA-Z0-9_]*="([^"\\]|\\.)*",?)*\})? '
                  r'(-?[0-9.e+-]+|NaN|\+Inf|-Inf)$')


def _parse(text: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        assert LINE.match(line), line
        key, _, value = line.rpartition(" ")
        out[key] = float(value)
    return out


def test_counter_gauge_histogram_render() -> None:
    r = Registry()
    c = r.counter("x_requests_total", "Requests.", ("route",))
    c.inc(route="/a")
    c.inc(2, route='/b"q')
    g = r.gauge("x_temp", "Temp.")
    g.set(1.5)
    h = r.histogram("x_seconds", "Latency.", buckets=(0.1, 1.0))
    for v in (0.05, 0.5, 5.0):
        h.observe(v)
    text = r.render()
    assert "# TYPE x_requests_total counter" in text
    assert "# TYPE x_seconds histogram" in text
    s = _parse(text)
    assert s['x_requests_total{route="/a"}'] == 1
    assert s['x_requests_total{route="/b\\"q"}'] == 2
    assert s["x_temp"] == 1.5
    assert s['x_seconds_bucket{le="0.1"}'] == 1
    assert s['x_seconds_bucket{le="1"}'] == 2      # cumulative
    assert s['x_seconds_bucket{le="+Inf"}'] == 3
    assert s["x_seconds_count"] == 3
    assert s["x_seconds_sum"] == pytest.approx(5.55)


def test_validation() -> None:
    r = Registry()
    with pytest.raises(ValueError):
        r.counter("bad-name", "x")
    c = r.counter("ok_total", "x", ("a",))
    with pytest.raises(ValueError):
        c.inc(-1, a="1")
    with pytest.raises(ValueError):
        c.inc(b="1")
    with pytest.raises(ValueError):
        r.histogram("h", "x", ("le",))
    assert r.counter("ok_total", "x", ("a",)) is c   # same definition → same object
    with pytest.raises(ValueError):
        r.gauge("ok_total", "x")


def test_unlabelled_counter_shows_zero_and_collectors_never_break_scrape() -> None:
    r = Registry()
    r.counter("y_total", "Y.")
    r.add_collector("ok", lambda: [Sample("z_value", "gauge", "Z.", math.inf)])

    def boom() -> list[Sample]:
        raise RuntimeError("nope")
    r.add_collector("boom", boom)
    s = _parse(r.render())
    assert s["y_total"] == 0
    assert s["z_value"] == math.inf
    assert s['trading_ai_collector_errors{collector="boom"}'] == 1


def test_access_rules() -> None:
    assert allowed("127.0.0.1", None, None)
    assert allowed("::1", None, None)
    assert not allowed("100.64.0.9", None, None)
    assert not allowed("100.64.0.9", "Bearer s3cret", None)
    assert allowed("100.64.0.9", "Bearer s3cret", "s3cret")
    assert not allowed("100.64.0.9", "Bearer wrong", "s3cret")
    assert not allowed("100.64.0.9", "Basic s3cret", "s3cret")


def test_token_from_file(tmp_path: Path) -> None:
    f = tmp_path / "tok"
    f.write_text("abc\n")
    assert metrics_token({"TRADING_METRICS_TOKEN_FILE": str(f)}) == "abc"
    assert metrics_token({"TRADING_METRICS_TOKEN": "x", "TRADING_METRICS_TOKEN_FILE": str(f)}) == "x"
    assert metrics_token({}) is None


def _app(tmp_path: Path, engine: Any = None, token: str | None = "tok") -> tuple[FastAPI, TradingMetrics]:
    app = FastAPI()

    @app.get("/api/v1/items/{item_id}")
    def item(item_id: str) -> dict[str, str]:
        return {"id": item_id}

    m = install_metrics(app, engine, metrics=TradingMetrics(Registry()), token=token,
                        backup_dir=tmp_path)
    return app, m


def test_endpoint_and_request_metrics(tmp_path: Path) -> None:
    app, m = _app(tmp_path)
    local = TestClient(app, client=("127.0.0.1", 1234))
    peer = TestClient(app, client=("100.100.1.2", 1234))
    for i in range(3):
        assert local.get(f"/api/v1/items/{i}").status_code == 200
    local.get("/nope")
    assert peer.get("/metrics").status_code == 403
    r = peer.get("/metrics", headers={"Authorization": "Bearer tok"})
    assert r.status_code == 200
    assert r.headers["content-type"] == CONTENT_TYPE
    s = _parse(local.get("/metrics").text)
    # Route templates, not raw paths: bounded label cardinality.
    assert s['trading_ai_http_requests_total{method="GET",route="/api/v1/items/{item_id}",status="200"}'] == 3
    assert s['trading_ai_http_requests_total{method="GET",route="unmatched",status="404"}'] == 1
    assert s['trading_ai_http_request_duration_seconds_count{method="GET",route="/api/v1/items/{item_id}"}'] == 3
    assert any(k.startswith("trading_ai_build_info{version=") for k in s)
    assert s["trading_ai_backups"] == 0


class FakeEngine:
    paper_mode = True

    def __init__(self) -> None:
        self.activity = ActivityLog()
        self._heartbeat_at: float | None = None
        self.status_calls = 0

    def heartbeat(self, max_age_seconds: float | None = None) -> None:
        self._heartbeat_at = time.monotonic()

    def is_alive(self) -> bool:
        return True

    def status(self) -> dict[str, Any]:
        self.status_calls += 1
        return {"running": True, "paper_mode": True, "paused": True, "risk_halted": False,
                "equity": 101_234.5, "open_positions": 3, "daily_pnl": -12.25,
                "circuit_breaker": {"tripped": False, "daily_loss_pct": 0.5,
                                    "drawdown_pct": 1.25},
                "reconciliation": {"ok": False}}


def test_engine_wiring_counts_activity_orders_and_cycles(tmp_path: Path) -> None:
    eng = FakeEngine()
    m = TradingMetrics(Registry())
    detach = attach_engine_metrics(eng, m)
    eng.activity.record("order", "BUY 1 AAPL", symbol="AAPL", side="buy", status="filled")
    eng.activity.record("pause", "paused")
    eng.heartbeat(30)
    eng.heartbeat(30)
    assert m.orders.value(side="buy", status="filled") == 1
    assert m.activity.value(kind="pause") == 1
    assert m.cycles.value() == 2
    assert m.last_cycle.value() == pytest.approx(time.time(), abs=5)
    detach()
    eng.heartbeat(30)
    assert m.cycles.value() == 2


def test_engine_collector_caches_status() -> None:
    eng = FakeEngine()
    eng.heartbeat()
    r = Registry()
    r.add_collector("engine", engine_collector(eng, cache_seconds=60))
    s = _parse(r.render())
    r.render()
    assert eng.status_calls == 1
    assert s["trading_ai_engine_alive"] == 1
    assert s["trading_ai_engine_paused"] == 1
    assert s["trading_ai_engine_risk_halted"] == 0
    assert s["trading_ai_equity"] == 101_234.5
    assert s["trading_ai_open_positions"] == 3
    assert s["trading_ai_daily_pnl"] == -12.25
    assert s["trading_ai_circuit_breaker_tripped"] == 0
    assert s["trading_ai_drawdown_pct"] == 1.25
    assert s["trading_ai_reconciliation_mismatch"] == 1
    assert 0 <= s["trading_ai_heartbeat_age_seconds"] < 5


def test_engine_collector_survives_broker_errors() -> None:
    eng = SimpleNamespace(is_alive=lambda: False,
                          status=lambda: (_ for _ in ()).throw(ConnectionError("down")))
    r = Registry()
    r.add_collector("engine", engine_collector(eng, cache_seconds=0))
    s = _parse(r.render())
    assert s["trading_ai_engine_alive"] == 0
    assert s["trading_ai_engine_status_ok"] == 0


def test_backup_collector_reads_backups_and_last_drill(tmp_path: Path) -> None:
    (tmp_path / "trading-20261219T023000Z.sqlite.gz").write_bytes(b"x")
    (tmp_path / "trading-20261220T023000Z.sqlite.gz").write_bytes(b"x")
    (tmp_path / "notes.txt").write_text("ignored")
    (tmp_path / "drills").mkdir()
    (tmp_path / "drills" / "last.json").write_text(json.dumps(
        {"ok": True, "finished_at_unix": 1_797_800_000.0, "restore_seconds": 1.5,
         "backup_age_seconds": 3600.0}))
    r = Registry()
    r.add_collector("b", backup_collector(tmp_path))
    s = _parse(r.render())
    assert s["trading_ai_backups"] == 2
    assert s["trading_ai_backup_last_timestamp_seconds"] == datetime(2026, 12, 20, 2, 30, tzinfo=UTC).timestamp()
    assert s["trading_ai_dr_drill_success"] == 1
    assert s["trading_ai_dr_drill_last_success_timestamp_seconds"] == 1_797_800_000
    assert s["trading_ai_dr_drill_restore_seconds"] == 1.5
