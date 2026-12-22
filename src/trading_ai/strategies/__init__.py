"""
Pluggable strategy framework.

* ``base``: ``Strategy`` protocol, ``StrategyContext``, ``TargetIntent``, ``StrategyMode``
* ``registry``: ``StrategyRegistry`` / ``default_registry()`` loading ``config/strategies.yaml``
* ``router``: ``StrategyRouter`` (a drop-in for ``SignalGenerator``) and ``build_routers``
* ``composite``: ``CompositeSignalStrategy`` around today's ``SignalGenerator``
* ``baselines``: ``MACrossStrategy``, ``RSIReversionStrategy``, ``SMATrendStrategy``
  (controls to beat)
* ``migration``: schema step v3 (``orders/fills.strategy_id``)
"""

from trading_ai.strategies.base import Strategy, StrategyContext, StrategyMode, TargetIntent
from trading_ai.strategies.baselines import MACrossStrategy, RSIReversionStrategy, SMATrendStrategy
from trading_ai.strategies.composite import CompositeSignalStrategy
from trading_ai.strategies.registry import (
    DEFAULT_CONFIG_PATH,
    StrategyConfigError,
    StrategyRegistry,
    StrategySpec,
    default_registry,
)
from trading_ai.strategies.router import ShadowRecord, StrategyRouter, build_routers

__all__ = [
    "DEFAULT_CONFIG_PATH",
    "CompositeSignalStrategy",
    "MACrossStrategy",
    "RSIReversionStrategy",
    "SMATrendStrategy",
    "ShadowRecord",
    "Strategy",
    "StrategyConfigError",
    "StrategyContext",
    "StrategyMode",
    "StrategyRegistry",
    "StrategyRouter",
    "StrategySpec",
    "TargetIntent",
    "build_routers",
    "default_registry",
]
