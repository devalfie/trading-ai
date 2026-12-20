"""Smoke test: one real iteration of `trading-ai run` with every feature on."""

from __future__ import annotations

import time

from click.testing import CliRunner

from trading_ai.main import cli


def test_run_one_cycle_with_paper_book_and_funding(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("TRADING_AI_DATA_PROVIDER", "synthetic")
    monkeypatch.setenv("TRADING_AI_DATABASE_URL", f"sqlite:///{tmp_path / 't.db'}")
    monkeypatch.delenv("TRADING_API_TOKEN", raising=False)

    def stop_after_first_cycle(_seconds: float) -> None:
        raise KeyboardInterrupt
    monkeypatch.setattr(time, "sleep", stop_after_first_cycle)

    result = CliRunner().invoke(cli, ["run", "--symbols", "AAPL,MSFT", "--paper-book", "main",
                                      "--timeframe", "1d"])
    out = result.output
    assert "Funding  : simulated" in out
    assert "no attribute" not in out and "Error" not in out, out
    assert "Stopped cleanly" in out and "Open positions are kept" in out
