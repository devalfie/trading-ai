"""
Strategy registry: which strategies exist, and which ones run.

``config/strategies.yaml`` lists the strategy *instances* to run::

    strategies:
      - id: composite            # unique, stored on every order (orders.strategy_id)
        kind: composite          # a registered factory
        enabled: true
        mode: paper              # shadow | paper | live
        capital_budget: 1.0      # share of equity this strategy may use, 0-1
        symbols: []              # empty = every traded symbol
        params: {min_composite_score: 0.15}

Validation is strict: an unknown kind, an unknown parameter, a bad mode, a
duplicate id or a budget outside 0-1 is an error at start-up, not a silent
default at 3 a.m.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml

from trading_ai.strategies.all_weather import AllWeatherParams, AllWeatherStrategy
from trading_ai.strategies.base import Strategy, StrategyMode
from trading_ai.strategies.baselines import (
    MACrossParams,
    MACrossStrategy,
    RSIReversionParams,
    RSIReversionStrategy,
    SMATrendParams,
    SMATrendStrategy,
)
from trading_ai.strategies.composite import COMPOSITE_PARAMS, composite_factory
from trading_ai.strategies.tsmom import TSMOMParams, TSMOMStrategy

DEFAULT_CONFIG_PATH = Path("config/strategies.yaml")
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")   # fits orders.strategy_id VARCHAR(64)
_SPEC_KEYS = frozenset({"id", "kind", "enabled", "mode", "capital_budget", "symbols", "params"})

Factory = Callable[[str, Mapping[str, Any]], Strategy]


class StrategyConfigError(ValueError):
    """The strategies file is invalid."""


@dataclass(frozen=True)
class StrategySpec:
    """One configured strategy instance."""

    id: str
    kind: str
    enabled: bool = True
    mode: StrategyMode = StrategyMode.SHADOW
    capital_budget: float = 1.0
    symbols: tuple[str, ...] = ()
    params: Mapping[str, Any] = field(default_factory=dict)

    def applies_to(self, symbol: str) -> bool:
        return not self.symbols or symbol in self.symbols


@dataclass(frozen=True)
class _Kind:
    factory: Factory
    allowed_params: frozenset[str]


class StrategyRegistry:
    """Maps a ``kind`` name to a factory and the parameters it accepts."""

    def __init__(self) -> None:
        self._kinds: dict[str, _Kind] = {}

    def register(self, kind: str, factory: Factory, allowed_params: Iterable[str]) -> None:
        if kind in self._kinds:
            raise ValueError(f"strategy kind {kind!r} is already registered")
        self._kinds[kind] = _Kind(factory, frozenset(allowed_params))

    @property
    def kinds(self) -> list[str]:
        return sorted(self._kinds)

    # ── config ───────────────────────────────────────────────

    def parse(self, raw: Any) -> list[StrategySpec]:
        """Validate a parsed YAML document and return the specs it lists."""
        if not isinstance(raw, Mapping) or not isinstance(raw.get("strategies"), list):
            raise StrategyConfigError("expected a mapping with a 'strategies' list")
        specs: list[StrategySpec] = []
        seen: set[str] = set()
        for i, entry in enumerate(raw["strategies"]):
            where = f"strategies[{i}]"
            if not isinstance(entry, Mapping):
                raise StrategyConfigError(f"{where}: expected a mapping")
            unknown = set(entry) - _SPEC_KEYS
            if unknown:
                raise StrategyConfigError(f"{where}: unknown keys {sorted(unknown)}")
            sid, kind = entry.get("id"), entry.get("kind")
            if not isinstance(sid, str) or not _ID_RE.match(sid):
                raise StrategyConfigError(
                    f"{where}: id must be lowercase letters, digits, '_', '.', '-' (max 64)")
            where = f"strategy {sid!r}"
            if sid in seen:
                raise StrategyConfigError(f"{where}: duplicate id")
            seen.add(sid)
            if kind not in self._kinds:
                raise StrategyConfigError(f"{where}: unknown kind {kind!r} (known: {self.kinds})")
            try:
                mode = StrategyMode(entry.get("mode", "shadow"))
            except ValueError:
                raise StrategyConfigError(
                    f"{where}: mode must be one of shadow, paper, live") from None
            budget = entry.get("capital_budget", 1.0)
            if isinstance(budget, bool) or not isinstance(budget, int | float) \
                    or not 0.0 <= float(budget) <= 1.0:
                raise StrategyConfigError(f"{where}: capital_budget must be a number in [0, 1]")
            enabled = entry.get("enabled", True)
            if not isinstance(enabled, bool):
                raise StrategyConfigError(f"{where}: enabled must be true or false")
            symbols = entry.get("symbols") or []
            if not isinstance(symbols, list) or not all(isinstance(s, str) for s in symbols):
                raise StrategyConfigError(f"{where}: symbols must be a list of tickers")
            params = entry.get("params") or {}
            if not isinstance(params, Mapping):
                raise StrategyConfigError(f"{where}: params must be a mapping")
            bad = set(params) - self._kinds[kind].allowed_params
            if bad:
                raise StrategyConfigError(
                    f"{where}: unknown params {sorted(bad)} for kind {kind!r} "
                    f"(allowed: {sorted(self._kinds[kind].allowed_params)})")
            spec = StrategySpec(id=sid, kind=kind, enabled=enabled, mode=mode,
                                capital_budget=float(budget),
                                symbols=tuple(s.upper() for s in symbols), params=dict(params))
            self._check_builds(spec)
            specs.append(spec)
        return specs

    def load(self, path: str | Path = DEFAULT_CONFIG_PATH) -> list[StrategySpec]:
        """Read and validate a strategies YAML file."""
        p = Path(path)
        try:
            raw = yaml.safe_load(p.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise StrategyConfigError(f"strategies file not found: {p}") from None
        except yaml.YAMLError as exc:
            raise StrategyConfigError(f"{p}: invalid YAML: {exc}") from None
        return self.parse(raw)

    def build(self, spec: StrategySpec, symbol: str) -> Strategy:
        """Create the strategy instance for one symbol."""
        return self._kinds[spec.kind].factory(symbol, spec.params)

    def _check_builds(self, spec: StrategySpec) -> None:
        # Parameter *values* are validated by the strategy's own constructor;
        # build once with a dummy symbol so bad values fail at load time.
        try:
            self.build(spec, "VALIDATE")
        except (TypeError, ValueError) as exc:
            raise StrategyConfigError(f"strategy {spec.id!r}: bad params: {exc}") from None


def _params_of(cls: type) -> frozenset[str]:
    return frozenset(f.name for f in fields(cls))


def default_registry(ml_ensemble: Any | None = None,
                     sentiment_analyser: Any | None = None) -> StrategyRegistry:
    """Registry with the built-in kinds: ``composite``, ``ma_cross``, ``rsi_reversion``,
    ``tsmom``, ``sma_trend``."""
    reg = StrategyRegistry()
    reg.register("composite", composite_factory(ml_ensemble, sentiment_analyser), COMPOSITE_PARAMS)
    reg.register("ma_cross",
                 lambda _sym, p: MACrossStrategy(MACrossParams(**dict(p))),
                 _params_of(MACrossParams))
    reg.register("rsi_reversion",
                 lambda _sym, p: RSIReversionStrategy(RSIReversionParams(**dict(p))),
                 _params_of(RSIReversionParams))
    reg.register("all_weather",
                 lambda _sym, p: AllWeatherStrategy(AllWeatherParams(**dict(p))),
                 _params_of(AllWeatherParams))
    reg.register("tsmom",
                 lambda _sym, p: TSMOMStrategy(TSMOMParams(**dict(p))),
                 _params_of(TSMOMParams))
    reg.register("sma_trend",
                 lambda _sym, p: SMATrendStrategy(SMATrendParams(**dict(p))),
                 _params_of(SMATrendParams))
    return reg
