"""A position that could not be closed must reach the phone, not just the log."""

from __future__ import annotations

from typing import Any

import pandas as pd

from tests.unit.test_limits import _engine

BAR = pd.DataFrame({"close": [100.0], "volume": [1e6]})


def refused(*_: Any, **__: Any) -> Any:
    raise RuntimeError("refused")


def critical(engine: Any, kind: str) -> list[str]:
    return [a.message for a in engine.activity.recent()
            if a.kind == kind and a.level == "critical"]


def test_kill_switch_reports_what_it_could_not_close() -> None:
    eng, broker = _engine()
    eng.on_bar("AAPL", BAR)
    broker.close_all_positions = lambda: []          # Alpaca skips a refused close
    eng.kill("test")
    assert any("could not close AAPL" in m for m in critical(eng, "kill"))


def test_clean_kill_reports_no_failure() -> None:
    eng, _ = _engine()
    eng.on_bar("AAPL", BAR)
    eng.kill("test")
    assert not any("could not close" in m for m in critical(eng, "kill"))


def test_failed_exit_is_reported_once_until_it_works() -> None:
    eng, broker = _engine()
    eng.on_bar("AAPL", BAR)
    close = broker.close_position
    broker.close_position = refused                  # type: ignore[method-assign]
    eng._close_position("AAPL", "stop-loss")
    eng._close_position("AAPL", "stop-loss")
    assert len(critical(eng, "error")) == 1

    broker.close_position = close                    # type: ignore[method-assign]
    eng._close_position("AAPL", "stop-loss")
    assert broker.get_position("AAPL") is None and len(critical(eng, "error")) == 1


def test_a_sell_that_fills_during_the_check_is_not_reported() -> None:
    eng, broker = _engine()
    eng.on_bar("AAPL", BAR)
    listed = broker.get_positions()
    eng.emergency_stop("test")
    broker.get_positions = lambda: listed            # read just before the fill
    eng._report_still_open("")
    assert not any("could not close" in m for m in critical(eng, "kill"))
