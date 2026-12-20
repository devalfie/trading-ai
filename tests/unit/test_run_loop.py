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
