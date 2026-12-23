"""
The paper-cash hooks ``trading-ai run`` hands to the trading service: the
T-bill sweep (on unless ``TRADING_SWEEP_ENABLED=false``) and daily dividends.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path
from typing import Any

from trading_ai.brokers.paper import PaperBroker
from trading_ai.portfolio import cash_sweep
from trading_ai.portfolio.dividends import DividendPayer, yfinance_dividends


def paper_accruals(broker: PaperBroker, provider: Any, *, book: str | None,
                   persist: bool, data_dir: Path = Path("data"),
                   feed: Callable[[str], Any] = yfinance_dividends,
                   on_income: Callable[[str, float], None] | None = None,
                   ) -> list[Callable[[datetime], Any]]:
    """
    ``persist`` is true only when the paper account itself is saved; state
    kept for an account that restarts from scratch would skip real payments.
    State files are per ``book`` so two accounts never share them.
    """
    suffix = f"_{book}" if book else ""
    hooks: list[Callable[[datetime], Any]] = []

    def credited(source: str, amount: float) -> None:
        if amount and on_income is not None:
            on_income(source, amount)

    sweep = cash_sweep.from_env(
        broker, provider,
        state_path=data_dir / f"cash_sweep{suffix}.json" if persist else None)
    if sweep is not None:
        hooks.append(lambda now: credited("interest", sweep.accrue()))

    payer = DividendPayer(
        broker, feed, data_dir / f"dividends_paid{suffix}.json" if persist else None)
    last_run: list[date] = []

    def dividends(now: datetime) -> None:
        if last_run != [now.date()]:
            credited("dividend", payer.run(now.date()))
            last_run[:] = [now.date()]

    hooks.append(dividends)
    return hooks
