"""Arena: candidates, ledger, scoring helpers and the leaderboard (no network, no replay)."""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

from trading_ai.research.arena.candidates import BUILTINS, Candidate, load_candidate
from trading_ai.research.arena.engine import WindowRun, env_overrides
from trading_ai.research.arena.leaderboard import latest, pass_bar, render
from trading_ai.research.arena.ledger import Ledger
from trading_ai.research.arena.scoring import gross_exposure, score
from trading_ai.research.arena.suites import SUITES, Window
from trading_ai.sim.runner import OrderRecord


def _rec(cand: str, sharpe: float, dd: float = -0.05, dsr: float = 0.99, suite: str = "tech4",
         t: str = "2026-12-21T00:00:00", env: dict | None = None) -> dict:
    return {"candidate": cand, "suite": suite, "window": suite, "time": t, "git_sha": "a" * 40,
            "config_hash": "h", "env": env or {},
            "score": {"sharpe": sharpe, "sharpe_ci": [0.0, 1.0], "dsr": dsr, "cagr": 0.01,
                      "max_drawdown": dd, "exposure": 0.05, "turnover": 1.0, "trades": 9,
                      "profit_factor": 1.2, "vs_buy_hold_cagr": -0.1, "n_trials": 3}}


def test_candidate_file_is_validated(tmp_path: Path) -> None:
    good = tmp_path / "idea.yaml"
    good.write_text("strategies:\n  - {id: t, kind: tsmom, mode: live, params: {}}\n"
                    "env: {TRADING_EXIT_TRAILING_PCT: 0.1}\n")
    c = load_candidate(str(good))
    assert c.name == "idea" and c.env == {"TRADING_EXIT_TRAILING_PCT": "0.1"}
    assert c.config_hash() != BUILTINS["tsmom_12_1"].config_hash()
    bad = tmp_path / "bad.yaml"
    bad.write_text("env: {HOME: /tmp}\n")
    with pytest.raises(ValueError, match="TRADING_"):
        load_candidate(str(bad))
    typo = tmp_path / "typo.yaml"
    typo.write_text("strategy: []\n")
    with pytest.raises(ValueError, match="unknown keys"):
        load_candidate(str(typo))


def test_champion_reads_the_repo_strategies_file() -> None:
    ids = [s["id"] for s in BUILTINS["champion"].resolved_strategies()]
    assert "composite" in ids
    assert Candidate("x").config_hash() == BUILTINS["champion"].config_hash()


def test_env_overrides_are_scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRADING_ARENA_PROBE", raising=False)
    monkeypatch.setenv("TRADING_ARENA_KEEP", "1")
    import os
    with env_overrides({"TRADING_ARENA_PROBE": "x", "TRADING_ARENA_KEEP": "2"}):
        assert os.environ["TRADING_ARENA_PROBE"] == "x"
    assert "TRADING_ARENA_PROBE" not in os.environ
    assert os.environ["TRADING_ARENA_KEEP"] == "1"


def test_ledger_counts_and_skips_torn_lines(tmp_path: Path) -> None:
    led = Ledger(tmp_path / "trials.jsonl")
    assert led.trial_count("tech4") == 0 and led.sharpe_std("tech4") is None
    for i in range(5):
        led.append(_rec("c", 0.1 * i))
    led.append(_rec("c", 1.0, suite="etf"))
    with led.path.open("a") as fh:
        fh.write('{"torn": \n')
    assert led.trial_count("tech4") == 5 and led.trial_count("etf") == 1
    assert led.sharpe_std("tech4") == pytest.approx(pd.Series([0, .1, .2, .3, .4]).std())


def test_suites_are_fixed() -> None:
    assert [(w.start, w.end) for w in SUITES["tech4"].windows] == [("2001-03-13", "2008-12-31")]
    assert [w.name for w in SUITES["bench"].windows] == ["TUNE", "HOLDOUT", "HOLDOUT2"]
    # Arena windows never touch the bench holdout years (2009-01 .. 2017-11).
    for name in ("tech4", "etf", "crisis"):
        for w in SUITES[name].windows:
            assert w.end < "2009-01-01" or w.start > "2017-11-30", w
    assert all(w.start >= "2024-01-01" for w in SUITES["locked"].windows)
    assert all(w.source.startswith("vault:") for w in SUITES["locked"].windows)


def test_window_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    import types

    from trading_ai.research.arena import suites

    fake = types.ModuleType("trading_ai.research.data")
    fake.universe = lambda g, asof, n: types.SimpleNamespace(  # type: ignore[attr-defined]
        symbols=tuple(f"{g}-{asof}-{i}" for i in range(n)))
    monkeypatch.setitem(sys.modules, "trading_ai.research.data", fake)
    w = Window("u", "2006-03-01", "2008-12-31", (), "universe:stocks_2005:2006-03-01:2")
    assert suites.resolve_symbols(w) == ("stocks_2005-2006-03-01-0", "stocks_2005-2006-03-01-1")
    v = Window("v", "2024-01-02", "2026-08-31", (), "vault:vault_stocks_2023:stocks_2019:2023-01-03:1")
    assert suites.resolve_symbols(v) == ("stocks_2019-2023-01-03-0",)
    with pytest.raises(ValueError, match="unknown price source"):
        suites.window_tape(Window("x", "2020-01-01", "2020-02-01", ("A",), "nowhere:x"))


def _run() -> WindowRun:
    idx = pd.date_range("2020-01-01", periods=30, freq="B", tz="UTC")
    px = pd.DataFrame({"close": 100.0}, index=idx)
    equity = pd.Series(100_000.0 + pd.Series(range(30), index=idx) * 10.0)
    t0 = idx[5].to_pydatetime()
    t1 = idx[15].to_pydatetime()
    orders = [OrderRecord(t0, "X", "buy", 100, "filled", 100.0, "", 1.0),
              OrderRecord(t1, "X", "sell", 100, "filled", 110.0, "", 1.0)]
    return WindowRun(Window("w", "2020-01-01", "2020-02-11", ("X",)), equity, orders,
                     {"X": px})


def test_gross_exposure_and_score() -> None:
    run = _run()
    expo = gross_exposure(run)
    assert expo.iloc[4] == 0.0
    assert expo.iloc[5] == pytest.approx(100 * 100.0 / run.equity.iloc[5])
    assert expo.iloc[20] == 0.0
    s = score(run, n_trials=4)
    assert s["trades"] == 1 and s["win_rate"] == 1.0 and s["n_trials"] == 4
    assert s["time_in_market"] == pytest.approx(10 / 30)
    assert s["max_drawdown"] == 0.0


def test_leaderboard_latest_and_pass_bar() -> None:
    recs = [_rec("champion", 0.3, dd=-0.05), _rec("tsmom_12_1", 0.5),
            _rec("idea", 0.2, t="2026-12-21T00:00:00"),
            _rec("idea", 0.6, dd=-0.07, t="2026-12-21T01:00:00"),
            _rec("risky", 0.9, dd=-0.09, env={"TRADING_LIMIT_MAX_ORDER_VALUE": "1e9"})]
    board = latest(recs)
    assert board["tech4"]["idea"]["tech4"]["score"]["sharpe"] == 0.6
    ok, why = pass_bar("idea", board)
    assert not ok and any(w.startswith("etf: not run") for w in why)  # etf/crisis not run
    assert not any(w.startswith("tech4") for w in why)                # suite 1 is beaten
    _, why_r = pass_bar("risky", board)
    assert any("1.5× champion" in w for w in why_r) and any("TRADING_LIMIT_" in w for w in why_r)
    md = render(recs)
    assert md.index("| risky |") < md.index("| idea |") < md.index("| champion |")
    assert "Trials so far: 5." in md


def test_multi_window_summary_waits_for_every_window() -> None:
    from trading_ai.research.arena.leaderboard import summary

    wins = {w.name: _rec("c", 0.2 * (i + 1), dd=-0.01 * (i + 1), suite="crisis")
            for i, w in enumerate(SUITES["crisis"].windows)}
    sm = summary(wins, "crisis")
    assert sm is not None
    assert sm["sharpe"] == pytest.approx(0.5) and sm["max_drawdown"] == pytest.approx(-0.04)
    assert sm["trades"] == 36 and len(sm["per_window"]) == 4
    del wins["crisis_2020"]
    assert summary(wins, "crisis") is None
