"""
Paper-only T-bill sweep: idle paper cash earns a short-Treasury ETF's total return.

No order is placed. The paper account's cash is credited with what the same
amount would have earned in the fund, less a spread cost whenever the swept
amount changes. The cash therefore stays spendable, the risk checks, position
count and reconciliation never see a fund position, and a saved paper account
restores correctly. Real brokers are refused: a live sweep needs real orders.

Call :meth:`CashSweep.accrue` once per trading cycle. Returns are taken from
*adjusted* closes (dividends reinvested), because a T-bill fund pays almost all
of its return as dividends; raw prices would show close to zero.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
from loguru import logger

from trading_ai.brokers.paper import PaperBroker
from trading_ai.core.models import TimeFrame

# A T-bill fund moving more than this per day of the gap means bad data.
MAX_DAILY_MOVE = 0.005
REFETCH_SECONDS = 3600.0


@dataclass(frozen=True)
class SweepConfig:
    symbol: str = "SGOV"
    reserve_pct: float = 0.05     # share of equity never swept
    cost_bps: float = 2.0         # spread + slippage on each change in the swept amount
    min_change: float = 500.0     # ignore smaller changes, to avoid paying to churn
    min_change_pct: float = 0.005  # ...or this share of equity, if that is less

    def __post_init__(self) -> None:
        if not 0.0 <= self.reserve_pct < 1.0:
            raise ValueError("reserve_pct must be in [0, 1)")
        if self.cost_bps < 0 or self.min_change < 0:
            raise ValueError("cost_bps and min_change must be >= 0")


class CashSweep:
    """
    Parameters
    ----------
    broker     : the paper broker whose idle cash is swept
    closes     : returns the fund's adjusted daily closes up to now
    state_path : optional JSON file, so a restart keeps the swept amount
    """

    def __init__(self, broker: PaperBroker, closes: Callable[[], pd.Series],
                 config: SweepConfig | None = None, state_path: Path | None = None) -> None:
        if not isinstance(broker, PaperBroker):
            raise TypeError("the T-bill sweep works with the paper broker only")
        self.broker = broker
        self.closes = closes
        self.config = config or SweepConfig()
        self.state_path = state_path
        self.swept = 0.0          # cash currently earning the fund's return
        self.earned = 0.0         # income credited, net of costs
        self._last: pd.Timestamp | None = None
        self._load()

    def accrue(self) -> float:
        """Credit the return since the last new close, then re-size. Returns the net credit."""
        try:
            closes = self.closes().dropna()
        except Exception as exc:  # noqa: BLE001 - a data outage must not stop trading
            logger.warning(f"Cash sweep skipped, no {self.config.symbol} prices: {exc}")
            return 0.0
        if closes.empty or (self._last is not None and closes.index[-1] <= self._last):
            return 0.0

        account = self.broker.get_account()
        cash = max(account.cash, 0.0)
        credit = 0.0
        if self._last is not None and self.swept > 0:
            before = closes.loc[:self._last]
            if before.empty:      # history no longer reaches the last date seen
                logger.warning("Cash sweep: price history has a gap; restarting from today")
            else:
                move = float(closes.iloc[-1] / before.iloc[-1] - 1)
                days = max(len(closes.loc[self._last:]) - 1, 1)
                if abs(move) > MAX_DAILY_MOVE * days:
                    logger.warning(f"Cash sweep: ignoring a {move:+.2%} move in "
                                   f"{self.config.symbol} (bad data?)")
                else:
                    # Cash spent since the last cycle earns nothing.
                    credit = min(self.swept, cash) * move

        target = max(cash + credit - self.config.reserve_pct * account.equity, 0.0)
        held = min(self.swept, cash)          # spending already sold this much
        credit -= max(self.swept - held, 0.0) * self.config.cost_bps / 10_000
        # A fixed 500 would leave a $1,000 account's sale proceeds idle for good.
        step = min(self.config.min_change, self.config.min_change_pct * account.equity)
        if abs(target - held) >= step:
            credit -= abs(target - held) * self.config.cost_bps / 10_000
            held = target
        credit = max(credit, -cash)
        if credit:
            self.broker.adjust_cash(credit)
        self.swept = min(held, max(cash + credit, 0.0))
        self._last = closes.index[-1]
        self.earned += credit
        self._save()
        return credit

    def _load(self) -> None:
        if self.state_path is None or not self.state_path.exists():
            return
        try:
            s = json.loads(self.state_path.read_text(encoding="utf-8"))
            if s["symbol"] == self.config.symbol:
                self.swept, self.earned = float(s["swept"]), float(s["earned"])
                self._last = pd.Timestamp(s["last"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.warning(f"Cash sweep: unreadable state, starting fresh: {exc}")

    def _save(self) -> None:
        if self.state_path is None or self._last is None:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"symbol": self.config.symbol, "swept": self.swept,
                                       "earned": self.earned, "last": self._last.isoformat()}),
                           encoding="utf-8")
            tmp.replace(self.state_path)
        except OSError as exc:
            logger.warning(f"Cash sweep: could not save state: {exc}")


def from_env(broker: Any, provider: Any, env: Mapping[str, str] | None = None,
             state_path: Path | None = Path("data/cash_sweep.json")) -> CashSweep | None:
    """
    The sweep ``trading-ai run`` should use on the built-in paper account, or
    ``None`` when turned off.

    ``TRADING_SWEEP_ENABLED=false`` turns it off; ``TRADING_SWEEP_SYMBOL`` picks the fund.
    ``provider`` is the engine's data provider (its bars are dividend-adjusted).
    """
    e = os.environ if env is None else env
    if e.get("TRADING_SWEEP_ENABLED", "").strip().lower() in ("0", "false", "no", "off"):
        return None
    config = SweepConfig(symbol=e.get("TRADING_SWEEP_SYMBOL", "").strip().upper() or "SGOV")

    last: list[tuple[float, pd.Series]] = []

    def closes() -> pd.Series:
        # Daily data: asking every cycle would only add calls to the price feed.
        if last and time.monotonic() - last[0][0] < REFETCH_SECONDS:
            return last[0][1]
        now = datetime.now(UTC).replace(tzinfo=None)
        bars = provider.get_bars(config.symbol, TimeFrame.D1,
                                 start=now - timedelta(days=60), end=now)
        # Today's bar is still moving; only finished days are paid.
        done = bars["close"][bars.index.date < now.date()]
        last[:] = [(time.monotonic(), done)]
        return done

    return CashSweep(broker, closes, config, state_path)
