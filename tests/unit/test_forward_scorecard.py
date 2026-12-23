"""The phone's answer to "is it beating cash or a share fund?"."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from tests.unit.test_forward_record import CAL, PoundProvider, dates, record
from trading_ai.api import forward as forward_api
from trading_ai.research.arena.candidates import BUILTINS, Candidate
from trading_ai.research.forward import scorecard as sc


@pytest.fixture
def db(tmp_path):
    return create_engine(f"sqlite:///{tmp_path / 'f.db'}")


@pytest.fixture
def filled(db, monkeypatch):
    """A record of 45 market days with the engine arm in it."""
    provider = PoundProvider()
    champion = Candidate("champion", strategies=BUILTINS["tsmom_12_1"].strategies)
    days = dates("2025-03-03", 46)
    for day in days:
        record(db, monkeypatch, day, provider, [champion], symbols=("AAPL", "MSFT"))
    return db, days


def test_no_record_says_so(db) -> None:
    card = sc.scorecard(db, CAL)
    assert card.status == "no_record" and card.days == 0 and not card.comparisons


def test_compares_in_pounds_and_claims_nothing_under_a_year(filled) -> None:
    db, days = filled
    card = sc.scorecard(db, CAL)
    assert card.days == len(days) - 1 and card.first == days[0] and card.last == days[-1]
    assert list(card.comparisons) == ["cash", "fund", "mix"]
    assert {c.state for c in card.comparisons.values()} == {"unclear"}
    assert card.status in ("unclear", "no_trades") and card.missed == 0 and card.chain_ok
    # The chart ends where the figures do.
    last = card.points[-1]
    for key in ("cash", "fund", "mix"):
        assert getattr(last, key) == pytest.approx(card.comparisons[key].other)
    assert last.engine == pytest.approx(card.comparisons["cash"].engine)
    assert card.points[0].day == days[0] and card.points[0].engine == 0


def test_since_judges_only_the_newer_setup(filled) -> None:
    db, days = filled
    card = sc.scorecard(db, CAL, since=days[30])
    assert card.days == len(days) - 31 and card.first == days[30]
    assert card.status == "too_early"
    assert card.trades <= sc.scorecard(db, CAL).trades
    assert sc.scorecard(db, CAL, since=date(2027, 1, 1)).status == "no_record"


def test_altered_history_shows_no_figures(filled) -> None:
    db, _ = filled
    with db.begin() as conn:
        conn.execute(text("UPDATE audit_log SET detail = replace(detail, 'fake', 'real')"))
    card = sc.scorecard(db, CAL)
    assert card.status == "untrusted" and not card.chain_ok and not card.points


@pytest.mark.parametrize(("days", "low", "high", "state"), [
    (39, 0.1, 0.2, "too_early"), (251, 0.1, 0.2, "unclear"), (252, 0.1, 0.2, "ahead"),
    (252, -0.2, -0.1, "behind"), (600, -0.1, 0.1, "unclear")])
def test_ahead_needs_a_year_and_a_gap_beyond_noise(days, low, high, state) -> None:
    assert sc._state(days, low, high) == state


def test_the_plain_share_fund_does_not_decide_the_verdict() -> None:
    def made(key: str, state: str) -> sc.Comparison:
        return sc.Comparison(key, key, 0.0, 0.0, 0.0, 0.0, state, "")

    states: dict[str, Any] = {"cash": "ahead", "fund": "behind", "mix": "ahead"}
    cards = {k: made(k, v) for k, v in states.items()}
    assert sc._verdict(300, 5, cards)[0] == "ahead"
    cards["mix"] = made("mix", "behind")
    assert sc._verdict(300, 5, cards)[1] == "No: behind a share fund at the same risk"


def test_api_serves_the_card_and_keeps_it_a_while(filled, monkeypatch) -> None:
    db, days = filled
    now, scored = [1000.0], []

    def counted(engine: Any) -> sc.Scorecard:
        scored.append(engine)
        return sc.scorecard(engine, CAL)

    monkeypatch.setattr(forward_api, "scorecard", counted)
    app = FastAPI()
    app.include_router(forward_api.forward_router(db, clock=lambda: now[0]))
    client = TestClient(app)
    body = client.get("/api/v1/forward").json()
    assert body["days"] == len(days) - 1 and body["min_days"] == 40
    assert [c["key"] for c in body["comparisons"]] == ["cash", "fund", "mix"]
    assert body["points"][0] == {"day": days[0].isoformat(), "engine": 0, "cash": 0,
                                 "fund": 0, "mix": 0}
    client.get("/api/v1/forward")
    assert len(scored) == 1
    now[0] += forward_api.CACHE_SECONDS + 1
    client.get("/api/v1/forward")
    assert len(scored) == 2
