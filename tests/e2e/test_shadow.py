"""
End-to-end: champion/challenger in shadow (PR 76, wired in PR 95).

With challengers configured, the service records one row per bar for the
champion (the live signal) and one per challenger, and nothing about what
trades changes: the same session with and without shadow places exactly the
same orders, even when a challenger raises or scribbles on the bars it is given.
"""

from __future__ import annotations

import random
import zlib
from typing import Any

import pandas as pd
import pytest
from sqlalchemy import select

from tests.e2e.harness import PriceFeed, RandomGenerator, Stack, StackConfig, make_signal
from trading_ai.core.models import SignalDirection
from trading_ai.mlops.shadow import CHAMPION, shadow_signals

SYMBOLS = ["AAPL", "MSFT"]
CYCLES = 40


class AlwaysLong:
    def __init__(self, symbol: str) -> None:
        self.symbol = symbol

    def generate(self, df_primary: pd.DataFrame, **_: Any) -> Any:
        return make_signal(self.symbol, SignalDirection.LONG, float(df_primary["close"].iloc[-1]))


class Broken:
    def __init__(self, symbol: str) -> None:
        self.symbol = symbol

    def generate(self, df_primary: pd.DataFrame, **_: Any) -> Any:
        raise RuntimeError("challenger bug")


class Vandal:
    """Scribbles on the bars it's given: must not reach the engine or later cycles."""

    def __init__(self, symbol: str) -> None:
        self.symbol = symbol

    def generate(self, df_primary: pd.DataFrame, **_: Any) -> Any:
        df_primary["close"] = df_primary["close"] * 3.0
        df_primary.drop(df_primary.index[:-5], inplace=True)
        return None


CHALLENGERS = {"always_long": AlwaysLong, "broken": Broken, "vandal": Vandal}


def _seeded(symbol: str) -> RandomGenerator:
    return RandomGenerator(symbol, random.Random(zlib.crc32(symbol.encode())), p_signal=0.3)


def _session(db_url: str, shadow: bool) -> tuple[list[tuple[Any, ...]], Stack]:
    cfg = StackConfig(symbols=SYMBOLS, shadow_challengers=dict(CHALLENGERS) if shadow else None)
    stack = Stack(db_url, cfg, generator_factory=_seeded)
    feed = PriceFeed(SYMBOLS, seed=21)
    signals: list[tuple[str, str]] = []
    for i in range(CYCLES):
        moves = {"AAPL": -0.06} if i == 20 else None     # one gap to trigger an exit
        res = stack.cycle(feed, moves)
        signals += [(s.symbol, s.direction.value) for s in res.signals]
    # Fill prices carry the paper broker's random slippage; what traded must match.
    orders = [(o["symbol"], o["side"], round(float(o["quantity"]), 6), o["status"])
              for o in reversed(stack.store.recent_orders(book=stack.book, limit=10_000))]
    stack.signals_seen = signals    # type: ignore[attr-defined]
    return orders, stack


def test_shadow_records_every_bar_and_never_changes_what_trades(tmp_path) -> None:  # type: ignore[no-untyped-def]
    plain_orders, plain = _session(f"sqlite:///{tmp_path / 'plain.db'}", shadow=False)
    shadow_orders, stack = _session(f"sqlite:///{tmp_path / 'shadow.db'}", shadow=True)
    try:
        assert len(plain_orders) >= 4, "session too quiet to compare"
        # Same orders in the same order; sizes follow equity, which carries the
        # paper broker's random slippage, so quantities match to 0.1%.
        assert [(o[0], o[1], o[3]) for o in shadow_orders] == \
               [(o[0], o[1], o[3]) for o in plain_orders]
        for a, b in zip(shadow_orders, plain_orders, strict=True):
            assert a[2] == pytest.approx(b[2], rel=1e-3), (a, b)
        assert stack.signals_seen == plain.signals_seen       # type: ignore[attr-defined]

        with stack.store.engine.connect() as conn:
            rows = pd.DataFrame([dict(r._mapping)
                                 for r in conn.execute(select(shadow_signals))])
        counts = rows.groupby("strategy").size().to_dict()
        # Every bar of every symbol: the champion and each working challenger;
        # the broken one leaves no rows (and no error).
        assert counts == {CHAMPION: CYCLES * len(SYMBOLS),
                          "always_long": CYCLES * len(SYMBOLS),
                          "vandal": CYCLES * len(SYMBOLS)}, counts
        assert (rows.loc[rows.strategy == "always_long", "position"] == 1).all()
        assert (rows.loc[rows.strategy == "vandal", "position"] == 0).all()
        # The champion rows are the live signals, bar by bar.
        champ = rows[(rows.strategy == CHAMPION) & (rows.position != 0)]
        live = stack.signals_seen     # type: ignore[attr-defined]
        assert sorted(champ.symbol) == sorted(s for s, _ in live)
        # The champion's close is the real close, not the vandal's tripled one.
        for sym in SYMBOLS:
            closes = rows[(rows.strategy == CHAMPION) & (rows.symbol == sym)].sort_values("bar_time")
            assert closes["close"].pct_change().abs().max() < 0.5
    finally:
        plain.stop()
        stack.stop()
