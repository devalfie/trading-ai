"""Smoke test: one real iteration of `trading-ai run` with every feature on."""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from trading_ai.main import cli
from trading_ai.runtime.service import TradingService


@pytest.fixture(autouse=True)
def one_cycle(monkeypatch: pytest.MonkeyPatch) -> None:
    """run_forever → one cycle over every symbol (market hours ignored), then Ctrl+C."""
    def run_once(self: TradingService) -> None:
        report = self.run_cycle(self.symbols)
        if self.on_cycle is not None:
            self.on_cycle(report)
        raise KeyboardInterrupt
    monkeypatch.setattr(TradingService, "run_forever", run_once)


def test_run_one_cycle_with_paper_book_and_funding(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("TRADING_AI_DATA_PROVIDER", "synthetic")
    monkeypatch.setenv("TRADING_AI_DATABASE_URL", f"sqlite:///{tmp_path / 't.db'}")
    monkeypatch.delenv("TRADING_API_TOKEN", raising=False)

    result = CliRunner().invoke(cli, ["run", "--symbols", "AAPL,MSFT", "--paper-book", "main",
                                      "--timeframe", "1d"])
    out = result.output
    assert "Funding  : simulated" in out
    assert "no attribute" not in out and "Error" not in out, out
    assert "Stopped cleanly" in out and "Open positions are kept" in out
    assert "Bar update" in out and "Equity:" in out


def test_rotate_token_cli(tmp_path) -> None:
    env = tmp_path / ".env"
    env.write_text("TRADING_API_TOKEN=old-old-old\nOTHER=1\n")
    result = CliRunner().invoke(cli, ["rotate-token", "TRADING_API_TOKEN", "--env-file", str(env)])
    assert result.exit_code == 0, result.output
    new = [ln for ln in env.read_text().splitlines() if ln.startswith("TRADING_API_TOKEN=")][0]
    assert new != "TRADING_API_TOKEN=old-old-old" and new.split("=", 1)[1] in result.output
    assert "OTHER=1" in env.read_text()


def test_run_with_alerts_configured(tmp_path, monkeypatch) -> None:
    import trading_ai.notify.subscriber as sub
    from trading_ai.notify.base import MemoryNotifier
    mem = MemoryNotifier()
    monkeypatch.setattr(sub, "notifier_from_env", lambda: mem)
    monkeypatch.setenv("TRADING_AI_DATA_PROVIDER", "synthetic")
    monkeypatch.setenv("TRADING_AI_DATABASE_URL", f"sqlite:///{tmp_path / 't.db'}")
    out = CliRunner().invoke(cli, ["run", "--symbols", "AAPL", "--paper-book", "x",
                                   "--timeframe", "1d"]).output
    assert "Alerts   : ntfy push notifications on" in out and "Stopped cleanly" in out


def test_run_with_api_wires_every_router(tmp_path, monkeypatch) -> None:
    """`run --with-api` builds the real app (devices, explanations, reports) without serving."""
    import uvicorn

    import trading_ai.api.server as server

    built: dict[str, set[str]] = {}
    real_install = server.install_security

    def capture(app, settings):  # type: ignore[no-untyped-def]
        built["routes"] = set(app.openapi()["paths"])
        return real_install(app, settings)
    monkeypatch.setattr(server, "install_security", capture)
    monkeypatch.setattr(uvicorn.Server, "run", lambda self: None)
    monkeypatch.setenv("TRADING_AI_DATA_PROVIDER", "synthetic")
    monkeypatch.setenv("TRADING_AI_DATABASE_URL", f"sqlite:///{tmp_path / 't.db'}")
    monkeypatch.setenv("TRADING_API_TOKEN", "r" * 40)
    monkeypatch.setenv("TRADING_EXEC_MODE", "smart")
    monkeypatch.setenv("TRADING_SHADOW_CHALLENGERS", "ma_cross_20_50")
    result = CliRunner().invoke(cli, ["run", "--symbols", "AAPL", "--paper-book", "api",
                                      "--timeframe", "1d", "--with-api"])
    assert "Phone API" in result.output and "Stopped cleanly" in result.output, result.output
    assert "Execution: smart orders" in result.output, result.output
    assert "Shadow   : challengers ma_cross_20_50" in result.output, result.output
    for path in ("/api/v1/pair", "/api/v1/trades/{trade_id}/explanation", "/api/v1/statements",
                 "/api/v1/exports/{kind}", "/api/v1/devices/me/push",
                 "/api/v1/controls/limits", "/api/v1/controls/limits/pending/{field}",
                 "/api/v1/strategies", "/api/v1/accounts", "/api/v1/execution/summary"):
        assert path in built["routes"], path
