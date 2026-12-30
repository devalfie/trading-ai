"""
trading_ai.engine.exits
=======================
Protective exits. The risk manager attaches a stop-loss and take-profit to
every entry order, but brokers here receive plain market orders, so nothing
would ever act on those levels. ``ExitManager`` does: once per cycle it
compares each open position's latest price with its levels and closes the
position when one is crossed.

* Levels are saved (``ExitStore``) so they survive restarts.
* Optional trailing stop (``TRADING_EXIT_TRAILING_PCT``): the stop follows
  the best price since entry and never moves back.
* Optional default stop (``TRADING_EXIT_DEFAULT_STOP_PCT``) for positions
  with no levels, e.g. ones opened before the engine started. Off by default
  so the engine never sells holdings you opened by hand unless you ask it to.
* Between bars the service also checks about once a minute
  (``TRADING_EXIT_CHECK_SECONDS``). That check only sells, and only when two
  different fresh quotes are both beyond the level, so one bad print can't.
  It acts on stops; take-profits wait for the bar's close unless
  ``TRADING_EXIT_INTRADAY_TARGETS`` is on. ``sim.runner`` replays the same rule
  from each day's low, so backtests count the stops the live loop would hit.
  It never moves a trailing stop: the backtest ratchets on bars.
* Exits keep running while the engine is paused: pause stops new entries,
  not protection. After a kill there is nothing left to protect.

Alpaca also holds a copy of each stop (see
``AlpacaBroker.sync_protective_stops``): good-till-cancelled for whole shares,
but only a day order for part of a share, which lapses at that day's close.
Take-profits and trailing updates still need the engine. A fast move or
overnight gap can fill beyond the stop.
"""

from __future__ import annotations

import math
import os
import threading
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from loguru import logger

from trading_ai.core.models import OrderSide, Position
from trading_ai.risk import policy

# Between-bar checks: how old a quote may be, how far apart the two confirming
# quotes may be, and the fastest allowed rate (broker request limits).
MAX_QUOTE_AGE = timedelta(seconds=180)
CONFIRM_WINDOW = timedelta(seconds=300)
MIN_CHECK_SECONDS = 15.0
INTENT_TTL = timedelta(days=4)     # covers an order sent before a long weekend
# Largest dividend taken off a stop, as a share of it. US exchanges move the
# ex-date of anything bigger to after payment, so one here is more likely an error.
MAX_DIVIDEND = 0.25
NEW_YORK = ZoneInfo("America/New_York")
LEVEL_DATES = {"stop_loss": "stop_from", "take_profit": "target_from", "best_price": "best_from"}


def _utc(at: datetime) -> datetime:
    return at if at.tzinfo else at.replace(tzinfo=UTC)      # SQLite drops the zone


def _price_day(at: datetime) -> str:
    return _utc(at).astimezone(NEW_YORK).date().isoformat()


@dataclass(frozen=True)
class Quote:
    price: float
    at: datetime                    # timezone-aware time the price traded


class _ExitStore(Protocol):
    def load(self) -> list[dict[str, Any]]: ...
    def save(self, symbol: str, values: dict[str, Any]) -> None: ...
    def remove(self, symbol: str) -> None: ...
    def save_intent(self, symbol: str, values: dict[str, Any]) -> None: ...
    def load_intents(self) -> list[dict[str, Any]]: ...
    def remove_intent(self, symbol: str) -> None: ...


@dataclass
class ExitLevels:
    side: str                       # "buy" (long) or "sell" (short)
    stop_loss: float | None = None
    take_profit: float | None = None
    trail_pct: float | None = None
    best_price: float | None = None
    broker_managed: bool = False      # bracket legs at the broker enforce them
    # The day (ISO, New York) whose prices each level is in: a dividend with an
    # ex-date up to then is already in it.
    stop_from: str | None = None
    target_from: str | None = None
    best_from: str | None = None

    def effective_stop(self) -> float | None:
        stops = [s for s in (self.stop_loss, self._trail_stop()) if s is not None]
        if not stops:
            return None
        return max(stops) if self.side == "buy" else min(stops)

    def _trail_stop(self) -> float | None:
        if not self.trail_pct or self.best_price is None:
            return None
        if self.side == "buy":
            return self.best_price * (1 - self.trail_pct)
        return self.best_price * (1 + self.trail_pct)


@dataclass(frozen=True)
class ExitConfig:
    trailing_pct: float | None = None
    default_stop_pct: float | None = None
    check_seconds: float = 60.0      # between-bar checks; 0 = bar closes only
    # Take profits between bars too (TRADING_EXIT_INTRADAY_TARGETS=1). Off: a
    # target is taken at the bar's close, stops are still checked every minute.
    intraday_targets: bool = False

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> ExitConfig:
        env = dict(os.environ) if env is None else env

        def pct(name: str) -> float | None:
            raw = env.get(name, "").strip()
            if not raw:
                return None
            v = float(raw)
            if not 0 < v < 1:
                raise ValueError(f"{name} must be between 0 and 1 (e.g. 0.05 for 5%)")
            return v
        raw = env.get("TRADING_EXIT_CHECK_SECONDS", "").strip()
        seconds = float(raw) if raw else cls.check_seconds
        if seconds != 0 and not (math.isfinite(seconds) and seconds >= MIN_CHECK_SECONDS):
            raise ValueError("TRADING_EXIT_CHECK_SECONDS must be 0 (off) or at least "
                             f"{MIN_CHECK_SECONDS:g}")
        return cls(trailing_pct=pct("TRADING_EXIT_TRAILING_PCT"),
                   default_stop_pct=pct("TRADING_EXIT_DEFAULT_STOP_PCT"),
                   check_seconds=seconds,
                   intraday_targets=env.get("TRADING_EXIT_INTRADAY_TARGETS", "").strip().lower()
                   in ("1", "true", "yes"))


class ExitManager:
    def __init__(self, config: ExitConfig | None = None, store: _ExitStore | None = None) -> None:
        self.config = config or ExitConfig()
        self._store = store
        self.clock: Callable[[], datetime] = lambda: datetime.now(UTC)   # the engine sets its own
        self._lock = threading.Lock()
        self._levels: dict[str, ExitLevels] = {}
        # symbol -> (which level, quote time) of an unconfirmed between-bar crossing
        self._unconfirmed: dict[str, tuple[str, datetime]] = {}
        self._bare_alerted: set[str] = set()
        # Levels known to be in the wrong prices (a split not yet applied).
        self._on_hold: set[str] = set()
        if store is not None:
            self._load()

    def attach_store(self, store: _ExitStore) -> None:
        """Late wiring (the engine is built before the database). Loads saved
        levels; raises if they can't be read, so nobody trades without their stops."""
        self._store = store
        self._load()

    def _load(self) -> None:
        assert self._store is not None
        rows = self._store.load()
        with self._lock:
            for row in rows:
                # A row from before these dates existed can't be in newer prices
                # than its last save. Too late a date only leaves a stop as it was.
                saved = _price_day(row["updated_at"]) if row.get("updated_at") else None
                self._levels[row["symbol"]] = ExitLevels(
                    side=row["side"], stop_loss=row["stop_loss"],
                    take_profit=row["take_profit"], trail_pct=row["trail_pct"],
                    best_price=row["best_price"],
                    broker_managed=bool(row.get("broker_managed")),
                    stop_from=row.get("stop_from") or saved,
                    target_from=row.get("target_from") or saved,
                    best_from=row.get("best_from") or saved)

    # ── registration ────────────────────────────────────────

    def set_levels(self, symbol: str, side: OrderSide, entry_price: float | None,
                   stop_loss: float | None, take_profit: float | None,
                   broker_managed: bool = False, as_of: datetime | None = None) -> None:
        """``as_of``: when these prices were current, if not now."""
        lv = ExitLevels(side=side.value, stop_loss=stop_loss, take_profit=take_profit,
                        trail_pct=None if broker_managed else self.config.trailing_pct,
                        best_price=entry_price, broker_managed=broker_managed)
        if lv.stop_loss is None and lv.take_profit is None and lv.trail_pct is None:
            self.forget_intent(symbol)
            return
        with self._lock:
            old = self._levels.get(symbol)
            day = _price_day(as_of or self.clock())
            for name, dated in LEVEL_DATES.items():     # a level carried over keeps its day
                same = old is not None and getattr(old, name) == getattr(lv, name)
                setattr(lv, dated, getattr(old, dated) if same else day)
            self._levels[symbol] = lv
            self._unconfirmed.pop(symbol, None)
        self._persist(symbol, lv)
        self.forget_intent(symbol)    # only once the levels themselves are saved

    # An entry can fill and the engine die before its levels are saved. The
    # intended levels are written first and picked up if the position appears.

    def intend(self, symbol: str, side: OrderSide, entry_price: float | None,
               stop_loss: float | None, take_profit: float | None) -> None:
        if self._store is not None:
            try:
                self._store.save_intent(symbol, {
                    "side": side.value, "entry_price": entry_price,
                    "stop_loss": stop_loss, "take_profit": take_profit})
            except Exception as exc:  # noqa: BLE001
                logger.error(f"Could not save the intended stop for {symbol}: {exc}")

    def forget_intent(self, symbol: str) -> None:
        if self._store is not None:
            try:
                self._store.remove_intent(symbol)
            except Exception as exc:  # noqa: BLE001
                logger.error(f"Could not clear the intended stop for {symbol}: {exc}")

    def _adopt_intent(self, symbol: str, pos: Position) -> ExitLevels | None:
        if self._store is None:
            return None
        try:
            rows = self._store.load_intents()
        except Exception as exc:  # noqa: BLE001
            logger.error(f"Could not read intended stops: {exc}")
            return None
        for row in rows:
            if (row["symbol"] == symbol and row["side"] == pos.side.value
                    and self._fresh(row)):
                logger.warning(f"Restoring the stop for {symbol}, saved before its order")
                self.set_levels(symbol, pos.side, row["entry_price"], row["stop_loss"],
                                row["take_profit"], as_of=_utc(row["created_at"]))
                return self.levels(symbol)
        return None

    def has_intents(self) -> bool:
        """Whether a saved stop is still waiting for its position (database only)."""
        if self._store is None:
            return False
        try:
            rows = self._store.load_intents()
        except Exception as exc:  # noqa: BLE001
            logger.error(f"Could not read intended stops: {exc}")
            return True
        return any(self._fresh(row) for row in rows)

    @staticmethod
    def _fresh(row: dict[str, Any]) -> bool:
        return bool(datetime.now(UTC) - _utc(row["created_at"]) <= INTENT_TTL)

    def levels(self, symbol: str) -> ExitLevels | None:
        with self._lock:
            return self._levels.get(symbol)

    def all_levels(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {s: {**asdict(lv), "effective_stop": lv.effective_stop()}
                    for s, lv in self._levels.items()}

    def restore(self, positions: list[Position],
                unprotected: Callable[[str], None] | None = None) -> None:
        """
        Give each held position its stop without waiting for a bar, so the
        between-bar check can watch it after a restart. Sells nothing.
        """
        held = {p.symbol: p for p in positions if p.quantity > 0}
        self._bare_alerted &= held.keys()      # bought again later: report again
        for sym, pos in held.items():
            if self._levels_for(sym, pos) is None:
                self._report_bare(sym, unprotected)

    def _report_bare(self, sym: str, unprotected: Callable[[str], None] | None) -> None:
        if unprotected is not None and sym not in self._bare_alerted:
            self._bare_alerted.add(sym)
            unprotected(sym)                   # reported, never sold on its own

    def hold(self, symbol: str) -> None:
        """Stop acting on a symbol's levels until :meth:`release`."""
        with self._lock:
            self._on_hold.add(symbol)
            self._unconfirmed.pop(symbol, None)

    def release(self, symbol: str) -> None:
        with self._lock:
            self._on_hold.discard(symbol)

    def on_hold(self, symbol: str) -> bool:
        with self._lock:
            return symbol in self._on_hold

    def apply_split(self, symbol: str, ratio: float) -> None:
        """Restate saved levels in post-split prices."""
        with self._lock:
            lv = self._levels.get(symbol)
            if lv is None or ratio <= 0:
                return
            for name in ("stop_loss", "take_profit", "best_price"):
                value = getattr(lv, name)
                if value is not None:
                    setattr(lv, name, value / ratio)
            self._unconfirmed.pop(symbol, None)
        self._persist(symbol, lv)

    def apply_dividend(self, symbol: str, per_share: float, ex_date: date) -> bool:
        """
        Take a cash dividend off the saved levels that are in prices from before
        ``ex_date``. The price falls by the dividend that morning without the
        holder losing anything. False = nothing to do. Raises ValueError for an amount too large to
        trust: the stop then stays where it is, so a holding may be sold too early
        (and a short bought back too late).
        """
        with self._lock:
            lv = self._levels.get(symbol)
            if lv is None or lv.broker_managed or symbol in self._on_hold:
                return False
            day = ex_date.isoformat()
            old = {name: value for name, dated in LEVEL_DATES.items()
                   if (value := getattr(lv, name)) is not None
                   and (getattr(lv, dated) or "") < day}
            if not old:
                return False
            if not (0 < per_share < MAX_DIVIDEND * min(old.values())):
                raise ValueError(f"dividend of {per_share:g} a share is not usable")
            for name, value in old.items():
                setattr(lv, name, value - per_share)
                setattr(lv, LEVEL_DATES[name], day)      # saved in the same row as the levels
            self._unconfirmed.pop(symbol, None)
        self._persist(symbol, lv)
        return True

    # ── per-cycle check ─────────────────────────────────────

    def check(self, positions: list[Position], price_of: Callable[[str], float | None],
              close: Callable[[str, str], None],
              unprotected: Callable[[str], None] | None = None,
              only: Callable[[str], bool] | None = None) -> list[str]:
        """Close positions whose stop or target is crossed. Returns closed symbols.
        ``only`` limits which positions may be sold; the rest are left as they are."""
        held = {p.symbol: p for p in positions if p.quantity > 0}
        closed: list[str] = []
        with self._lock:
            for sym in [s for s in self._levels if s not in held]:
                del self._levels[sym]
                self._unpersist(sym)

        self._bare_alerted &= held.keys()
        for sym, pos in held.items():
            if only is not None and not only(sym):
                continue
            lv = self._levels_for(sym, pos)
            if lv is None:
                self._report_bare(sym, unprotected)
                continue
            price = price_of(sym) or pos.last_price
            if not price:
                continue
            if lv.side != pos.side.value:  # position flipped: old levels are meaningless
                with self._lock:
                    self._levels.pop(sym, None)
                self._unpersist(sym)
                continue
            if lv.broker_managed or self.on_hold(sym):
                continue  # Alpaca's bracket legs will close it; don't race them
            self._ratchet(sym, lv, price)
            reason = self._crossed(lv, price)
            if reason:
                logger.warning(f"Protective exit: {sym} {reason} at {price:.4f}")
                close(sym, f"{reason} at {price:.4f}")
                closed.append(sym)
        return closed

    def check_between_bars(self, positions: list[Position], quotes: Mapping[str, Quote],
                           now: datetime,
                           close: Callable[[str, str, float], None]) -> list[str]:
        """
        Sell positions whose saved stop or target is crossed by two successive
        fresh quotes. Reads levels only: no ratchet, no default stops, no
        clean-up, so the bar-close :meth:`check` stays in charge of those.
        """
        closed: list[str] = []
        for pos in positions:
            sym = pos.symbol
            lv = self.levels(sym)
            quote = quotes.get(sym)
            if (lv is None or quote is None or pos.quantity <= 0 or lv.broker_managed
                    or lv.side != pos.side.value or self.on_hold(sym)):
                continue
            if not (math.isfinite(quote.price) and quote.price > 0
                    and -MAX_QUOTE_AGE <= now - quote.at <= MAX_QUOTE_AGE):
                continue                      # bad or stale: neither confirms nor clears
            reason = self._crossed(lv, quote.price)
            if (reason is not None and reason.startswith("take-profit")
                    and not self.config.intraday_targets):
                reason = None                 # left to the bar-close check
            if reason is None:
                self._unconfirmed.pop(sym, None)
                continue
            kind = reason.split(" ", 1)[0]    # "stop-loss" or "take-profit"
            first = self._unconfirmed.get(sym)
            if (first is None or first[0] != kind
                    or quote.at - first[1] > CONFIRM_WINDOW):
                self._unconfirmed[sym] = (kind, quote.at)
                continue
            if quote.at <= first[1]:
                continue                      # the same trade again
            del self._unconfirmed[sym]
            logger.warning(f"Protective exit: {sym} {reason} at {quote.price:.4f}")
            close(sym, f"{reason} at {quote.price:.4f}", quote.price)
            closed.append(sym)
        return closed

    # ── internals ───────────────────────────────────────────

    def _levels_for(self, sym: str, pos: Position) -> ExitLevels | None:
        with self._lock:
            lv = self._levels.get(sym)
        if lv is None:
            lv = self._adopt_intent(sym, pos)
        if lv is not None or not self.config.default_stop_pct:
            return lv
        entry = pos.avg_entry_price
        pct = self.config.default_stop_pct
        stop = entry * (1 - pct) if pos.side == OrderSide.BUY else entry * (1 + pct)
        logger.info(f"Applying default {pct:.0%} stop to {sym} at {stop:.4f}")
        self.set_levels(sym, pos.side, pos.last_price or entry, stop, None)
        return self.levels(sym)

    def _ratchet(self, sym: str, lv: ExitLevels, price: float) -> None:
        if not lv.trail_pct:
            return
        better = (lv.best_price is None
                  or (lv.side == "buy" and price > lv.best_price)
                  or (lv.side == "sell" and price < lv.best_price))
        if better:
            lv.best_price = price
            lv.best_from = _price_day(self.clock())
            self._persist(sym, lv)

    @staticmethod
    def _crossed(lv: ExitLevels, price: float) -> str | None:
        stop = lv.effective_stop()
        if lv.side == "buy":
            if stop is not None and policy.stop_crossed(True, price, stop):
                return f"stop-loss {stop:.4f} hit"
            if lv.take_profit is not None and price >= lv.take_profit:
                return f"take-profit {lv.take_profit:.4f} hit"
        else:
            if stop is not None and policy.stop_crossed(False, price, stop):
                return f"stop-loss {stop:.4f} hit"
            if lv.take_profit is not None and price <= lv.take_profit:
                return f"take-profit {lv.take_profit:.4f} hit"
        return None

    def _persist(self, sym: str, lv: ExitLevels) -> None:
        if self._store is not None:
            try:
                self._store.save(sym, asdict(lv))
            except Exception as exc:  # noqa: BLE001
                logger.error(f"Could not save exit levels for {sym}: {exc}")

    def _unpersist(self, sym: str) -> None:
        if self._store is not None:
            try:
                self._store.remove(sym)
            except Exception as exc:  # noqa: BLE001
                logger.error(f"Could not remove exit levels for {sym}: {exc}")
