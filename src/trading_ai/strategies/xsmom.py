"""
Cross-sectional momentum: hold the strongest members of an index.

On the first trading day of each month every member is ranked by its past
return, skipping the most recent month (Jegadeesh & Titman 1993). The top
``top_n`` are bought and kept until they fall out of the top ``keep_n``.
Optionally nothing is held while the market is below its moving average.

Two parts, because a strategy only sees one symbol at a time:

* ``MomentumSelector`` ranks the whole index and is shared by every symbol.
* ``XSMOMStrategy`` turns "is this symbol on the list?" into intents.

Research only: it is not in the strategy registry, so ``config/strategies.yaml``
cannot run it. Results: docs/research-log.md, H7-01.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field
from types import MappingProxyType
from typing import Any

import numpy as np
import pandas as pd

from trading_ai.core.models import SignalDirection
from trading_ai.indicators.volatility import atr
from trading_ai.strategies.base import StrategyContext, TargetIntent

# Below any sensible RiskParameters.min_confidence. An exit is expressed as SHORT,
# which closes a long; the low conviction means it can never open a short, even
# on an engine that allows them.
EXIT_CONVICTION = 0.01


@dataclass(frozen=True)
class XSMOMParams:
    lookback: int = 252
    skip: int = 21
    top_n: int = 15
    keep_n: int = 30             # a holding stays until it ranks below this
    risk_adjusted: bool = False  # rank by return / volatility instead of return
    calm_half: bool = False      # rank only the less volatile half of the index
    market_sma: int = 200        # hold nothing while the market is below it; 0 = off
    daily_filter: bool = False   # check the market every day, not only at each ranking
    atr_period: int = 20
    stop_atr: float = 4.0

    def __post_init__(self) -> None:
        if not 0 <= self.skip < self.lookback:
            raise ValueError("need 0 <= skip < lookback")
        if not 1 <= self.top_n <= self.keep_n:
            raise ValueError("need 1 <= top_n <= keep_n")
        if self.stop_atr <= 0 or self.market_sma < 0:
            raise ValueError("stop_atr must be > 0 and market_sma >= 0")


class MomentumSelector:
    """
    The list of stocks to hold on any day, from prices up to that day only.

    ``closes`` has one column per stock and NaN where it did not trade.
    ``members(day)`` returns the index members on that day. ``market`` is an
    index level for the ``market_sma`` filter. ``score`` replaces the momentum
    ranking (used for random-pick controls): it gets the closes up to the day
    and must return one number per column (or leave a column out).
    """

    def __init__(self, cfg: XSMOMParams, closes: pd.DataFrame,
                 members: Callable[[pd.Timestamp], Iterable[str]],
                 market: pd.Series | None = None,
                 score: Callable[[pd.DataFrame], pd.Series] | None = None) -> None:
        if cfg.market_sma and market is None:
            raise ValueError("market_sma needs a market series")
        self.cfg = cfg
        self._closes = closes
        self._members = members
        self._market = market
        self._score = score or self.momentum
        days = closes.index
        new_month = np.r_[False, days.month[1:] != days.month[:-1]]
        self._rebalances = [int(i) for i in np.flatnonzero(new_month) if i >= cfg.lookback]
        self._lists: list[dict[str, int]] = []      # one per rebalance so far

    def momentum(self, past: pd.DataFrame) -> pd.Series:
        window = past.iloc[-1 - self.cfg.lookback:len(past) - self.cfg.skip]
        ret = window.iloc[-1] / window.iloc[0] - 1
        if not (self.cfg.risk_adjusted or self.cfg.calm_half):
            return ret
        vol = window.pct_change(fill_method=None).std().replace(0.0, np.nan)
        if self.cfg.calm_half:
            ret = ret[vol <= vol.median()]
        return ret / vol[ret.index] if self.cfg.risk_adjusted else ret

    def period(self, day: pd.Timestamp) -> int:
        """Which rebalance is in force on ``day`` (-1 = before the first)."""
        pos = int(self._closes.index.searchsorted(day, side="right")) - 1
        return int(np.searchsorted(self._rebalances, pos, side="right")) - 1

    def targets(self, day: pd.Timestamp) -> dict[str, int]:
        """{symbol: rank, 0 = strongest} to hold after the close of ``day``."""
        k = self.period(day)
        while len(self._lists) <= k:
            self._lists.append(self._rebalance(self._rebalances[len(self._lists)]))
        if k < 0 or (self.cfg.daily_filter and not self._market_ok(day)):
            return {}
        return self._lists[k]

    def _market_ok(self, day: pd.Timestamp) -> bool:
        if not self.cfg.market_sma or self._market is None:
            return True
        recent = self._market.loc[:day].tail(self.cfg.market_sma)
        return len(recent) == self.cfg.market_sma and bool(recent.iloc[-1] >= recent.mean())

    def _rebalance(self, pos: int) -> dict[str, int]:
        past = self._closes.iloc[:pos + 1]
        day = past.index[-1]
        if not self._market_ok(day):
            return {}
        members = past.columns.intersection(list(self._members(day)))
        past = past[members]
        score = self._score(past.loc[:, past.iloc[-1].notna()]).dropna()
        ranked = sorted(score.index, key=lambda s: (-score[s], s))
        rank = {s: i for i, s in enumerate(ranked)}
        held = self._lists[-1] if self._lists else {}
        keep = [s for s in ranked[:self.cfg.keep_n] if s in held][:self.cfg.top_n]
        fresh = [s for s in ranked if s not in keep][:self.cfg.top_n - len(keep)]
        return {s: rank[s] for s in sorted([*keep, *fresh], key=rank.__getitem__)}


@dataclass
class XSMOMStrategy:
    """
    Buys ``symbol`` while the selector lists it and sells it once it does not.

    A position that hits its stop is not bought back before the next monthly
    ranking. That memory is lost on a restart.
    """

    selector: MomentumSelector
    name: str = "xsmom"
    version: str = "1"
    _held_in: int = field(default=-1, repr=False)

    @property
    def warmup_bars(self) -> int:
        return self.selector.cfg.atr_period + 1    # the ranking has its own history

    @property
    def params(self) -> Mapping[str, Any]:
        return MappingProxyType(asdict(self.selector.cfg))

    def on_bars(self, ctx: StrategyContext) -> list[TargetIntent]:
        cfg = self.selector.cfg
        day = ctx.df.index[-1]
        rank = self.selector.targets(day).get(ctx.symbol)
        period = self.selector.period(day)
        if ctx.symbol in ctx.positions:
            self._held_in = period
            if rank is not None:
                return []
            return [TargetIntent(symbol=ctx.symbol, direction=SignalDirection.SHORT,
                                 conviction=EXIT_CONVICTION,
                                 rationale="no longer among the strongest, or market below trend")]
        if rank is None or self._held_in == period:
            return []
        price = ctx.last_price
        a = float(atr(ctx.df, cfg.atr_period).iloc[-1])
        if not np.isfinite(a) or a <= 0:
            return []
        stop = max(price - cfg.stop_atr * a, price * 0.05)
        return [TargetIntent(
            symbol=ctx.symbol, direction=SignalDirection.LONG, conviction=1.0,
            stop=stop,
            # Without a target the risk manager sets one at 1.5x the stop
            # distance, which would sell the winners this strategy exists to hold.
            target=price * 10,
            rationale=f"momentum rank {rank + 1}",
        )]
