"""
trading_ai.controls.bounded
===========================
Hard trading limits that the owner can change from the phone, within bounds:

* **Ceilings come from ``.env``** (``TRADING_LIMIT_*``, see ``TradingLimits.from_env``).
  Nothing set from the phone can ever exceed them; raising a ceiling needs shell access
  to the server and a restart.
* **Tightening is instant.** Lowering a limit takes effect on the next order.
* **Loosening waits** (default 1 hour, ``TRADING_CONTROLS_LOOSEN_DELAY_MINUTES``, never
  less than 15). Until then the change is *pending* and can be cancelled; tightening the
  same limit again also cancels it. So a stolen, unlocked phone can't quietly raise risk:
  the owner gets an hour (and an alert) to notice.
* **Every request is audited** (who, old, new, applied or pending) in the hash-chained
  audit log, and overrides survive restarts (own table ``control_limit_overrides``).

Every adjustable limit is "lower = safer", which keeps the rules simple.
"""

from __future__ import annotations

import math
import os
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from loguru import logger
from sqlalchemy import Column, DateTime, Float, MetaData, String, Table, delete, select
from sqlalchemy.engine import Engine

from trading_ai.risk.limits import TradingLimits

DELAY_ENV = "TRADING_CONTROLS_LOOSEN_DELAY_MINUTES"
DEFAULT_DELAY = timedelta(hours=1)
MIN_DELAY = timedelta(minutes=15)


@dataclass(frozen=True)
class Knob:
    """One adjustable limit. ``field`` is the TradingLimits field it overrides."""

    field: str
    label: str
    unit: str            # "money" | "ratio" | "count"
    description: str

    @property
    def integer(self) -> bool:
        return self.unit == "count"


KNOBS: dict[str, Knob] = {k.field: k for k in (
    Knob("max_order_value", "Largest single order", "money",
         "Biggest order value the engine may send."),
    Knob("max_position_value", "Largest position", "money",
         "Biggest value one symbol may reach after an order."),
    Knob("max_gross_exposure", "Total exposure", "ratio",
         "Sum of all position values as a share of equity (1.0 = 100%)."),
    Knob("max_orders_per_day", "Orders per day", "count",
         "New orders allowed per day."),
    Knob("max_orders_per_minute", "Orders per minute", "count",
         "New orders allowed per minute."),
    Knob("daily_loss_limit_pct", "Daily loss stop", "ratio",
         "Circuit breaker: pause when equity is down this much on the day (0.03 = 3%)."),
    Knob("max_drawdown_pct", "Drawdown stop", "ratio",
         "Circuit breaker: pause when equity is this far below its peak (0.10 = 10%)."),
)}


class ControlsError(ValueError):
    """A change the server refuses (unknown limit, above the ceiling, bad number)."""


@dataclass(frozen=True)
class LimitChange:
    """Result of one requested change."""

    field: str
    old: float
    new: float
    state: str                       # "applied" | "pending" | "unchanged"
    effective_at: datetime | None = None


@dataclass
class _Entry:
    override: float | None = None            # applied value below the ceiling
    pending: float | None = None             # requested looser value, waiting
    pending_at: datetime | None = None       # when it takes effect
    updated_by: str | None = None


metadata = MetaData()

overrides_table = Table(
    "control_limit_overrides", metadata,
    Column("field", String(64), primary_key=True),
    Column("override", Float, nullable=True),
    Column("pending", Float, nullable=True),
    Column("pending_at", DateTime(timezone=True), nullable=True),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("updated_by", String(128), nullable=True),
)


def _aware(ts: datetime | None) -> datetime | None:
    if ts is None:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)  # SQLite drops the zone


class LimitOverrideStore:
    """Durable overrides. Own MetaData: no schema version needed."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def create_tables(self) -> None:
        metadata.create_all(self.engine)

    def load(self) -> dict[str, _Entry]:
        with self.engine.connect() as conn:
            rows = conn.execute(select(overrides_table)).mappings().all()
        return {r["field"]: _Entry(r["override"], r["pending"], _aware(r["pending_at"]), r["updated_by"])
                for r in rows if r["field"] in KNOBS}

    def save(self, field: str, entry: _Entry, now: datetime) -> None:
        with self.engine.begin() as conn:
            conn.execute(delete(overrides_table).where(overrides_table.c.field == field))
            if entry.override is not None or entry.pending is not None:
                conn.execute(overrides_table.insert().values(
                    field=field, override=entry.override, pending=entry.pending,
                    pending_at=entry.pending_at, updated_at=now, updated_by=entry.updated_by))


def loosen_delay_from_env(env: Mapping[str, str] | None = None) -> timedelta:
    raw = (os.environ if env is None else env).get(DELAY_ENV, "").strip()
    if not raw:
        return DEFAULT_DELAY
    try:
        minutes = float(raw)
    except ValueError as exc:
        raise ControlsError(f"{DELAY_ENV} must be a number of minutes") from exc
    return max(MIN_DELAY, timedelta(minutes=minutes))


class BoundedLimits:
    """
    The effective limits = ceilings (``.env``) lowered by phone overrides.

    ``on_change(limits)`` is called with the new effective TradingLimits whenever they
    change (tighten, a pending loosen coming due, cancel). Wire it to the engine, for
    example with :func:`apply_to_engine`. Call :meth:`tick` regularly (every engine cycle
    or from :meth:`start`'s thread) so pending changes take effect on time.
    """

    def __init__(
        self,
        ceilings: TradingLimits,
        *,
        store: LimitOverrideStore | None = None,
        audit: Any = None,
        on_change: Callable[[TradingLimits], None] | None = None,
        loosen_delay: timedelta = DEFAULT_DELAY,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if loosen_delay < MIN_DELAY:
            raise ControlsError(f"loosen delay must be at least {MIN_DELAY}")
        self.ceilings = ceilings
        self._store = store
        self._audit = audit
        self._on_change = on_change
        self._delay = loosen_delay
        self._clock = clock
        self._lock = threading.RLock()
        self._entries: dict[str, _Entry] = store.load() if store else {}
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.tick()          # promote anything that came due while the server was down
        self._notify()

    # ── reading ─────────────────────────────────────────────

    def effective(self) -> TradingLimits:
        with self._lock:
            values: dict[str, Any] = {}
            for field in KNOBS:
                ceiling = getattr(self.ceilings, field)
                override = self._entries.get(field, _Entry()).override
                values[field] = ceiling if override is None else min(override, ceiling)
            return replace(self.ceilings, **values)

    def describe(self) -> list[dict[str, Any]]:
        """Every knob with its ceiling, current value and any pending loosen (for the API)."""
        eff = self.effective()
        with self._lock:
            out = []
            for field, knob in KNOBS.items():
                e = self._entries.get(field, _Entry())
                out.append({
                    "field": field, "label": knob.label, "unit": knob.unit,
                    "description": knob.description,
                    "ceiling": getattr(self.ceilings, field),
                    "value": getattr(eff, field),
                    "pending": None if e.pending is None else {
                        "value": e.pending, "effective_at": e.pending_at.isoformat() if e.pending_at else None,
                        "requested_by": e.updated_by,
                    },
                })
            return out

    @property
    def loosen_delay(self) -> timedelta:
        return self._delay

    # ── changing ────────────────────────────────────────────

    def request(self, changes: Mapping[str, float], actor: str) -> list[LimitChange]:
        """Apply tightenings now; schedule loosenings. All-or-nothing validation."""
        if not changes:
            raise ControlsError("no changes")
        cleaned = {field: self._validate(field, value) for field, value in changes.items()}
        now = self._clock()
        results: list[LimitChange] = []
        with self._lock:
            current = self.effective()
            for field, new in cleaned.items():
                old = float(getattr(current, field))
                e = self._entries.setdefault(field, _Entry())
                ceiling = float(getattr(self.ceilings, field))
                if new <= old:
                    # Tighten (or restate the current value): instant, and cancels any pending loosen.
                    had_pending = e.pending is not None
                    e.override = None if new >= ceiling else new
                    e.pending = e.pending_at = None
                    e.updated_by = actor
                    state = "applied" if new < old or had_pending else "unchanged"
                    results.append(LimitChange(field, old, new, state))
                else:
                    e.pending, e.pending_at, e.updated_by = new, now + self._delay, actor
                    results.append(LimitChange(field, old, new, "pending", e.pending_at))
                self._persist(field, now)
            for r in results:
                self._record(actor, "limits.tighten" if r.state != "pending" else "limits.loosen_requested",
                             r.field, old=r.old, new=r.new, state=r.state,
                             effective_at=r.effective_at.isoformat() if r.effective_at else None)
        if any(r.state == "applied" for r in results):
            self._notify()
        return results

    def cancel_pending(self, field: str, actor: str) -> bool:
        if field not in KNOBS:
            raise ControlsError(f"unknown limit {field!r}")
        with self._lock:
            e = self._entries.get(field)
            if e is None or e.pending is None:
                return False
            value = e.pending
            e.pending = e.pending_at = None
            e.updated_by = actor
            self._persist(field, self._clock())
            self._record(actor, "limits.loosen_cancelled", field, new=value)
        return True

    def tick(self) -> list[str]:
        """Promote pending loosenings that are due. Returns the fields that changed."""
        now = self._clock()
        promoted: list[str] = []
        with self._lock:
            for field, e in self._entries.items():
                if e.pending is None or e.pending_at is None or e.pending_at > now:
                    continue
                ceiling = float(getattr(self.ceilings, field))
                value = min(e.pending, ceiling)        # the ceiling may have been lowered since
                old = float(getattr(self.effective(), field))
                e.override = None if value >= ceiling else value
                e.pending = e.pending_at = None
                self._persist(field, now)
                self._record(e.updated_by or "unknown", "limits.loosen_applied", field, old=old, new=value)
                promoted.append(field)
        if promoted:
            logger.warning(f"controls: loosened {', '.join(promoted)} after the waiting period")
            self._notify()
        return promoted

    def start(self, interval: float = 30.0) -> None:
        """Background thread that calls :meth:`tick` (if the engine doesn't)."""
        if self._thread is not None:
            return
        self._stop.clear()

        def loop() -> None:
            while not self._stop.wait(interval):
                try:
                    self.tick()
                except Exception as exc:  # noqa: BLE001 - keep ticking
                    logger.error(f"controls: tick failed: {exc}")

        self._thread = threading.Thread(target=loop, name="bounded-limits", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    # ── internals ───────────────────────────────────────────

    def _validate(self, field: str, value: Any) -> float:
        knob = KNOBS.get(field)
        if knob is None:
            raise ControlsError(f"unknown limit {field!r}")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ControlsError(f"{field}: must be a number")
        v = float(value)
        if not math.isfinite(v) or v <= 0:
            raise ControlsError(f"{field}: must be a positive number")
        if knob.integer and v != int(v):
            raise ControlsError(f"{field}: must be a whole number")
        if knob.unit == "ratio" and field != "max_gross_exposure" and v >= 1:
            raise ControlsError(f"{field}: must be below 1 (0.05 = 5%)")
        ceiling = float(getattr(self.ceilings, field))
        if v > ceiling:
            raise ControlsError(f"{field}: {v:g} is above the server's ceiling {ceiling:g} "
                                f"(raise TRADING_LIMIT_{field.upper()} in .env to allow it)")
        return v

    def _persist(self, field: str, now: datetime) -> None:
        if self._store is not None:
            self._store.save(field, self._entries[field], now)

    def _record(self, actor: str, action: str, field: str, **detail: Any) -> None:
        if self._audit is not None:
            self._audit.record(actor, action, "ok", target=field, **detail)

    def _notify(self) -> None:
        if self._on_change is not None:
            try:
                self._on_change(self.effective())
            except Exception as exc:  # noqa: BLE001 - a hook must not undo the change
                logger.error(f"controls: applying new limits failed: {exc}")


def apply_to_engine(engine: Any) -> Callable[[TradingLimits], None]:
    """``on_change`` hook for a DecisionEngine: new limits for its gate and breaker."""
    def apply(limits: TradingLimits) -> None:
        if hasattr(engine, "set_limits"):
            engine.set_limits(limits)
            return
        engine.gate.limits = limits
        engine.breaker.limits = limits
    return apply
