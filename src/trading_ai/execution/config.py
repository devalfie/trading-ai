"""Execution settings (``TRADING_EXEC_*``), all optional; the default is ``off``."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

Mode = Literal["off", "smart"]
Fallback = Literal["market", "cancel"]


@dataclass(frozen=True)
class ExecutionConfig:
    mode: Mode = "off"
    """off = every order goes to the broker unchanged; smart = work engine market orders."""
    limit_offset_bps: float = 2.0
    """How far past the touch the marketable limit goes (buy: ask + offset)."""
    max_slippage_bps: float = 50.0
    """The limit never goes further than this from the arrival mid (a price cap)."""
    limit_timeout_s: float = 20.0
    """A child limit that hasn't filled after this long is cancelled."""
    fallback: Fallback = "market"
    """What to do with the unfilled rest after the timeout: market order, or drop it."""
    twap_min_notional: float = 25_000.0
    """Orders at least this big (quantity x mid) are split into TWAP slices."""
    twap_slices: int = 5
    twap_interval_s: float = 60.0
    """Time between the start of one slice and the next."""
    fallback_half_spread_bps: float = 1.0
    """Half spread assumed when the broker has no bid/ask (paper, crypto)."""
    tick_interval_s: float = 1.0
    """How often the worker thread advances working orders."""

    def __post_init__(self) -> None:
        if self.mode not in ("off", "smart"):
            raise ValueError(f"TRADING_EXEC_MODE must be off or smart, not {self.mode!r}")
        if self.fallback not in ("market", "cancel"):
            raise ValueError(f"TRADING_EXEC_FALLBACK must be market or cancel, not {self.fallback!r}")
        if self.twap_slices < 1:
            raise ValueError("TRADING_EXEC_TWAP_SLICES must be at least 1")
        for name in ("limit_offset_bps", "max_slippage_bps", "limit_timeout_s",
                     "twap_min_notional", "twap_interval_s", "fallback_half_spread_bps"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must not be negative")
        if self.tick_interval_s <= 0:
            raise ValueError("TRADING_EXEC_TICK_S must be positive")

    @property
    def enabled(self) -> bool:
        return self.mode == "smart"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ExecutionConfig:
        e = os.environ if env is None else env

        def num(name: str, default: float) -> float:
            raw = (e.get(name) or "").strip()
            return float(raw) if raw else default

        return cls(
            mode=(e.get("TRADING_EXEC_MODE") or "off").strip().lower(),  # type: ignore[arg-type]
            limit_offset_bps=num("TRADING_EXEC_LIMIT_OFFSET_BPS", cls.limit_offset_bps),
            max_slippage_bps=num("TRADING_EXEC_MAX_SLIPPAGE_BPS", cls.max_slippage_bps),
            limit_timeout_s=num("TRADING_EXEC_LIMIT_TIMEOUT_S", cls.limit_timeout_s),
            fallback=(e.get("TRADING_EXEC_FALLBACK") or "market").strip().lower(),  # type: ignore[arg-type]
            twap_min_notional=num("TRADING_EXEC_TWAP_MIN_NOTIONAL", cls.twap_min_notional),
            twap_slices=int(num("TRADING_EXEC_TWAP_SLICES", cls.twap_slices)),
            twap_interval_s=num("TRADING_EXEC_TWAP_INTERVAL_S", cls.twap_interval_s),
            fallback_half_spread_bps=num("TRADING_EXEC_HALF_SPREAD_BPS",
                                         cls.fallback_half_spread_bps),
            tick_interval_s=num("TRADING_EXEC_TICK_S", cls.tick_interval_s),
        )
