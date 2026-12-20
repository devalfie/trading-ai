"""
End-to-end through the real entry point: ``trading-ai run --with-api``.

The other e2e tests build the app the way main.run does, so they can't catch a
mistake in main.run's own wiring (PR 55 shipped a TypeError at startup of
``run --with-api``, fixed in PR 58). This test starts the real command with a
real uvicorn server on a free loopback port, runs one real service cycle, and
then talks to the API over HTTP the way the phone does before stopping it with
the same KeyboardInterrupt path as Ctrl+C / SIGTERM.
"""

from __future__ import annotations

import socket
import time
from typing import Any

import httpx
import pytest

READ = "e2e-run-read-token-" + "r" * 32
CONTROL = "e2e-run-control-token-" + "c" * 32


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_for_api(base: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            httpx.get(f"{base}/readyz", timeout=1.0)
            return
        except httpx.TransportError:
            time.sleep(0.05)
    raise AssertionError(f"API did not come up at {base}")


def test_run_with_api_serves_the_phone_and_stops_cleanly(
        tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    import uvicorn
    from click.testing import CliRunner

    from trading_ai.main import cli
    from trading_ai.runtime.service import TradingService
    from trading_ai.storage import TradingStore
    from trading_ai.storage.audit import AuditLog

    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    db_url = f"sqlite:///{tmp_path / 'run.db'}"
    monkeypatch.setenv("TRADING_AI_DATABASE_URL", db_url)
    monkeypatch.setenv("TRADING_API_TOKEN", READ)
    monkeypatch.setenv("TRADING_API_CONTROL_TOKEN", CONTROL)
    monkeypatch.setenv("TRADING_PUSH_DISABLED", "1")

    # Keep a handle on the real server so the test can shut it down.
    servers: list[Any] = []
    real_run = uvicorn.Server.run

    def tracked_run(self: Any, *a: Any, **kw: Any) -> Any:
        servers.append(self)
        return real_run(self, *a, **kw)
    monkeypatch.setattr(uvicorn.Server, "run", tracked_run)

    seen: dict[str, Any] = {}

    def one_cycle_then_stop(self: TradingService) -> None:
        """Instead of waiting for market hours: one real cycle, phone calls, Ctrl+C."""
        self.start()
        report = self.run_cycle(symbols=["AAPL"])
        seen["statuses"] = [r.status for r in report.results]
        _wait_for_api(base)
        read = {"Authorization": f"Bearer {READ}"}
        control = {"Authorization": f"Bearer {CONTROL}"}
        with httpx.Client(base_url=base, timeout=10.0) as http:
            seen["healthz"] = http.get("/healthz").status_code
            seen["no_token"] = http.get("/api/v1/account").status_code
            for path in ("/api/v1/account", "/api/v1/positions", "/api/v1/status",
                         "/api/v1/activity", "/api/v1/equity", "/api/v1/funding",
                         "/api/v1/statements"):
                seen[path] = http.get(path, headers=read).status_code
            seen["read_pause"] = http.post("/api/v1/control/pause", headers=read,
                                           json={"reason": "x"}).status_code
            seen["pause"] = http.post("/api/v1/control/pause", headers=control,
                                      json={"reason": "e2e run --with-api"}).json()
            seen["status"] = http.get("/api/v1/status", headers=read).json()
        raise KeyboardInterrupt
    monkeypatch.setattr(TradingService, "run_forever", one_cycle_then_stop)

    try:
        result = CliRunner().invoke(cli, ["run", "--symbols", "AAPL", "--paper-book", "phone",
                                          "--timeframe", "1d", "--with-api",
                                          "--api-port", str(port)])
    finally:
        for server in servers:
            server.should_exit = True
    out = result.output
    assert result.exception is None or isinstance(result.exception, SystemExit), out
    assert result.exit_code == 0, out
    assert "Phone API" in out and "Stopped cleanly" in out, out

    # The cycle ran through the real service without errors.
    assert seen["statuses"] and all(s in ("signal", "no signal", "stale")
                                    for s in seen["statuses"]), seen["statuses"]
    # The phone's view over real HTTP.
    assert seen["healthz"] == 200
    assert seen["no_token"] == 401
    for path in ("/api/v1/account", "/api/v1/positions", "/api/v1/status",
                 "/api/v1/activity", "/api/v1/equity", "/api/v1/funding",
                 "/api/v1/statements"):
        assert seen[path] == 200, (path, seen[path])
    assert seen["read_pause"] == 403          # read token can't use controls
    assert seen["status"]["paused"] is True   # control token can
    # The pause is audited in the same database the engine writes.
    store = TradingStore(db_url)
    try:
        actions = [e["action"] for e in AuditLog(store.engine).entries()]
    finally:
        store.dispose()
    assert any("pause" in a for a in actions), actions


def test_run_with_api_under_phone_load(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    """
    Soak through the real entry point: many service cycles while a phone thread
    polls every read endpoint and tightens/loosens limits at the same time.
    Nothing may 5xx, every cycle must finish, the audit hash chain must verify
    and the engine must end on the limits the phone set. TRADING_E2E_RUN_CYCLES
    makes it longer (the nightly gate can raise it).
    """
    import os
    import threading

    import uvicorn
    from click.testing import CliRunner

    from trading_ai.main import cli
    from trading_ai.runtime.service import TradingService
    from trading_ai.storage import TradingStore
    from trading_ai.storage.chain import verify_audit_log

    cycles = int(os.environ.get("TRADING_E2E_RUN_CYCLES", "40"))
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    db_url = f"sqlite:///{tmp_path / 'run.db'}"
    monkeypatch.setenv("TRADING_AI_DATABASE_URL", db_url)
    monkeypatch.setenv("TRADING_API_TOKEN", READ)
    monkeypatch.setenv("TRADING_API_CONTROL_TOKEN", CONTROL)
    monkeypatch.setenv("TRADING_PUSH_DISABLED", "1")
    # The phone makes many writes quickly; the soak isn't testing the rate limiter.
    monkeypatch.setenv("TRADING_API_WRITE_RATE_PER_MINUTE", "100000")
    monkeypatch.setenv("TRADING_API_WRITE_BURST", "100000")

    servers: list[Any] = []
    real_run = uvicorn.Server.run

    def tracked_run(self: Any, *a: Any, **kw: Any) -> Any:
        servers.append(self)
        return real_run(self, *a, **kw)
    monkeypatch.setattr(uvicorn.Server, "run", tracked_run)

    seen: dict[str, Any] = {"statuses": [], "codes": [], "errors": []}
    stop_phone = threading.Event()

    def phone() -> None:
        read = {"Authorization": f"Bearer {READ}"}
        control = {"Authorization": f"Bearer {CONTROL}"}
        paths = ("/api/v1/account", "/api/v1/positions", "/api/v1/status", "/api/v1/risk",
                 "/api/v1/activity", "/api/v1/equity", "/api/v1/controls/limits",
                 "/api/v1/trades", "/api/v1/funding")
        values = (10_000.0, 5_000.0, 20_000.0, 2_500.0)
        i = 0
        with httpx.Client(base_url=base, timeout=10.0) as http:
            while not stop_phone.is_set():
                try:
                    for p in paths:
                        seen["codes"].append((p, http.get(p, headers=read).status_code))
                    # Alternate tighten and (pending) loosen requests.
                    r = http.post("/api/v1/controls/limits", headers=control,
                                  json={"changes": {"max_order_value": values[i % len(values)]}})
                    seen["codes"].append(("POST limits", r.status_code))
                    i += 1
                except Exception as exc:  # noqa: BLE001 - recorded, asserted below
                    seen["errors"].append(repr(exc))
        seen["phone_requests"] = i

    def many_cycles(self: TradingService) -> None:
        self.start()
        _wait_for_api(base)
        t = threading.Thread(target=phone, daemon=True)
        t.start()
        for _ in range(cycles):
            report = self.run_cycle(symbols=["AAPL", "MSFT"])
            seen["statuses"] += [r.status for r in report.results]
        stop_phone.set()
        t.join(timeout=30)
        with httpx.Client(base_url=base, timeout=10.0) as http:
            r = http.post("/api/v1/controls/limits", headers={"Authorization": f"Bearer {CONTROL}"},
                          json={"changes": {"max_order_value": 1_234.0}})
            seen["final"] = r.status_code
        seen["engine_limit"] = self.engine.limits.max_order_value
        seen["gate_limit"] = self.engine.gate.limits.max_order_value
        raise KeyboardInterrupt
    monkeypatch.setattr(TradingService, "run_forever", many_cycles)

    try:
        result = CliRunner().invoke(cli, ["run", "--symbols", "AAPL,MSFT", "--paper-book", "load",
                                          "--timeframe", "1d", "--with-api",
                                          "--api-port", str(port)])
    finally:
        stop_phone.set()
        for server in servers:
            server.should_exit = True
    assert result.exit_code == 0 and "Stopped cleanly" in result.output, result.output
    assert not seen["errors"], seen["errors"][:5]
    assert len(seen["statuses"]) == 2 * cycles
    assert all(s in ("signal", "no signal", "stale") for s in seen["statuses"]), \
        sorted(set(seen["statuses"]))
    bad = [(p, c) for p, c in seen["codes"] if c != 200]
    assert not bad, bad[:10]
    assert seen.get("phone_requests", 0) > 0
    assert seen["final"] == 200
    assert seen["engine_limit"] == seen["gate_limit"] == 1_234.0

    store = TradingStore(db_url)
    try:
        report = verify_audit_log(store.engine)
    finally:
        store.dispose()
    assert report.ok, report.summary()
    assert report.checked >= seen["phone_requests"]
