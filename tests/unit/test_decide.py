"""DecisionEngine.decide(): the decision path without execution side effects."""

from __future__ import annotations

import pandas as pd

from tests.unit.test_limits import _engine

BAR = pd.DataFrame({"close": [100.0], "volume": [1e6]})


def test_decide_sizes_an_order_but_submits_nothing() -> None:
    eng, broker = _engine()
    d = eng.decide("AAPL", BAR)
    assert d.signal is not None and d.order is not None and d.skipped is None
    assert broker.get_positions() == []
    assert eng.gate.usage()["orders_today"] == 0


def test_decide_matches_what_on_bar_submits() -> None:
    dry, _ = _engine()
    planned = dry.decide("AAPL", BAR).order
    live, broker = _engine()
    live.on_bar("AAPL", BAR)
    [pos] = broker.get_positions()
    assert planned is not None
    assert (pos.side, pos.quantity) == (planned.side, planned.quantity)


def test_decide_when_paused_reports_signal_only() -> None:
    eng, _ = _engine()
    eng.pause("test")
    d = eng.decide("AAPL", BAR)
    assert d.signal is not None and d.order is None and d.skipped == "paused"


def test_decide_calls_hooks() -> None:
    eng, _ = _engine()
    seen: list[object] = []
    eng.decide("AAPL", BAR, on_signal=seen.append)
    assert len(seen) == 1


def test_daily_entry_count_resets_on_a_new_day() -> None:
    from datetime import UTC, datetime, timedelta

    now = [datetime(2026, 12, 18, 15, tzinfo=UTC)]
    eng, _ = _engine()
    eng._now = lambda: now[0]
    eng._signal_count_today["AAPL"] = eng._config.max_signals_per_day
    eng._roll_day()
    eng._signal_count_today["AAPL"] = eng._config.max_signals_per_day
    assert not eng._can_signal("AAPL")
    now[0] += timedelta(days=1)
    assert eng._can_signal("AAPL")


def test_no_pyramiding_by_default() -> None:
    eng, broker = _engine()
    eng.on_bar("AAPL", BAR)
    eng._last_signal["AAPL"] = None          # skip cooldown
    d = eng.decide("AAPL", BAR)
    assert d.skipped == "already positioned" and d.order is None
    assert len(broker.get_positions()) == 1
