"""
End-to-end: two paper books on one database (schema v6). Each book's
deposits and withdrawals stay in that book: cash conservation, the ledger
and the phone API hold per book, and a restart keeps them apart.
"""

from __future__ import annotations

import pytest

from tests.e2e.harness import READ_TOKEN, PriceFeed, StackConfig, check_invariants


def _ok(stack, capital):  # noqa: ANN001
    problems = check_invariants(stack, capital)
    assert not problems, "\n".join(problems)


def test_two_books_keep_their_own_money(make_system, feed: PriceFeed) -> None:  # noqa: ANN001
    a = make_system(StackConfig(paper_book="alpha"))
    b = make_system(StackConfig(paper_book="beta"))
    a.stack.cycle(feed)
    b.stack.cycle(feed)
    cash_a = a.stack.broker.get_account().cash
    cash_b = b.stack.broker.get_account().cash

    assert a.stack.transfer("deposit", 5_000)["status"] == "settled"
    assert b.stack.transfer("withdrawal", 300)["status"] == "settled"
    # The simulated provider moves broker cash at once: each book only by its own transfer.
    assert a.stack.broker.get_account().cash == pytest.approx(cash_a + 5_000)
    assert b.stack.broker.get_account().cash == pytest.approx(cash_b - 300)
    a.stack.cycle(feed)
    b.stack.cycle(feed)
    _ok(a.stack, a.cfg.capital)
    _ok(b.stack, b.cfg.capital)

    # Each phone sees only its own book's money.
    sa = a.stack.client.get("/api/v1/funding", headers=a.stack.auth(READ_TOKEN)).json()
    sb = b.stack.client.get("/api/v1/funding", headers=b.stack.auth(READ_TOKEN)).json()
    assert sa["net_deposited"] == 5_000 and sb["net_deposited"] == -300
    ta = a.stack.client.get("/api/v1/funding/transfers", headers=a.stack.auth(READ_TOKEN)).json()
    tb = b.stack.client.get("/api/v1/funding/transfers", headers=b.stack.auth(READ_TOKEN)).json()
    assert [t["direction"] for t in ta] == ["deposit"]
    assert [t["direction"] for t in tb] == ["withdrawal"]

    # Restart both on the same database: still separate.
    a.restart()
    b.restart()
    a.stack.cycle(feed)
    b.stack.cycle(feed)
    _ok(a.stack, a.cfg.capital)
    _ok(b.stack, b.cfg.capital)
    assert a.stack.funding.summary()["net_deposited"] == 5_000
    assert b.stack.funding.summary()["net_deposited"] == -300
