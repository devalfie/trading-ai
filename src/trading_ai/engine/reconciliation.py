"""
trading_ai.engine.reconciliation
================================
Keeps our records honest against the broker, which is the source of truth.

At startup ``Reconciler.startup()``:
  * saves any open orders at the broker that the database doesn't know
    about (e.g. placed by hand or by a previous crashed run), and
  * compares the positions implied by our recorded fills (the trade
    ledger) with the broker's actual positions. Differences found here
    are reported and accepted as a baseline — they come from activity
    before this run (positions opened before the database existed,
    manual trades while the engine was off).

Every cycle ``Reconciler.check()`` repeats the position comparison
relative to that baseline. A *new* difference means a fill happened that
the engine didn't record (manual trade, broker-side stop, missed update).
If it persists for ``confirm_cycles`` checks in a row — one-cycle gaps are
normal while a fill is in flight — the engine is paused so a human can look.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from loguru import logger

from trading_ai.brokers.base import AbstractBroker
from trading_ai.core.models import OrderSide, Position

_TOL = 1e-6


@dataclass(frozen=True)
class PositionDiff:
    symbol: str
    expected: float   # signed qty our ledger implies (long > 0, short < 0)
    actual: float     # signed qty the broker reports

    @property
    def difference(self) -> float:
        return self.actual - self.expected

    def describe(self) -> str:
        return (f"{self.symbol}: records say {self.expected:+g}, "
                f"broker has {self.actual:+g}")


@dataclass
class ReconciliationReport:
    checked_at: datetime
    diffs: list[PositionDiff] = field(default_factory=list)
    adopted_orders: int = 0
    error: str | None = None

    @property
    def ok(self) -> bool:
        return not self.diffs and self.error is None

    def issues(self) -> list[str]:
        out = [d.describe() for d in self.diffs]
        if self.error:
            out.append(f"check failed: {self.error}")
        return out


def signed_positions(positions: list[Position]) -> dict[str, float]:
    out: dict[str, float] = {}
    for p in positions:
        q = abs(p.quantity)
        out[p.symbol] = out.get(p.symbol, 0.0) + (q if p.side == OrderSide.BUY else -q)
    return out


def diff_positions(expected: dict[str, float], actual: dict[str, float],
                   tol: float = _TOL) -> list[PositionDiff]:
    diffs = []
    for sym in sorted(set(expected) | set(actual)):
        e, a = expected.get(sym, 0.0), actual.get(sym, 0.0)
        if abs(a - e) > tol:
            diffs.append(PositionDiff(sym, e, a))
    return diffs


class Reconciler:
    """
    Parameters
    ----------
    broker         : the live broker (source of truth)
    expected       : returns the signed positions our records imply
    adopt_order    : saves a broker order we didn't know about (optional)
    known_order    : True if an order id is already in our records (optional)
    on_mismatch    : called with a reason when a confirmed new mismatch appears
    confirm_cycles : consecutive failing checks before ``on_mismatch`` fires
    """

    def __init__(
        self,
        broker: AbstractBroker,
        expected: Callable[[], dict[str, float]],
        adopt_order: Callable[[Any], None] | None = None,
        known_order: Callable[[str], bool] | None = None,
        on_mismatch: Callable[[str], None] | None = None,
        confirm_cycles: int = 2,
    ) -> None:
        self._broker = broker
        self._expected = expected
        self._adopt = adopt_order
        self._known = known_order
        self._on_mismatch = on_mismatch
        self._confirm = max(1, confirm_cycles)
        self._baseline: dict[str, float] = {}
        self._strikes = 0
        self._alerted = False
        self.startup_report: ReconciliationReport | None = None
        self.last_report: ReconciliationReport | None = None

    # ── startup ─────────────────────────────────────────────

    def startup(self) -> ReconciliationReport:
        report = ReconciliationReport(checked_at=datetime.now(UTC))
        try:
            if self._adopt is not None:
                for order in self._broker.get_open_orders():
                    if self._known is None or not self._known(order.order_id):
                        self._adopt(order)
                        report.adopted_orders += 1
            diffs = diff_positions(self._expected(),
                                   signed_positions(self._broker.get_positions()))
            report.diffs = diffs
            self._baseline = {d.symbol: d.difference for d in diffs}
        except Exception as exc:  # noqa: BLE001
            report.error = f"{type(exc).__name__}: {exc}"
            logger.error(f"Startup reconciliation failed: {report.error}")
        for issue in report.issues():
            logger.warning(f"Reconciliation (startup, accepted as baseline): {issue}")
        if report.adopted_orders:
            logger.warning(f"Reconciliation: saved {report.adopted_orders} open broker "
                           "order(s) that were missing from the database")
        self.startup_report = self.last_report = report
        return report

    # ── every cycle ─────────────────────────────────────────

    _unreadable = False

    def check(self) -> ReconciliationReport:
        report = ReconciliationReport(checked_at=datetime.now(UTC))
        try:
            expected = self._expected()
            # Shift expectations by the accepted startup differences.
            for sym, delta in self._baseline.items():
                expected[sym] = expected.get(sym, 0.0) + delta
            report.diffs = diff_positions(expected,
                                          signed_positions(self._broker.get_positions()))
        except Exception as exc:  # noqa: BLE001
            # A broker outage is not a mismatch; don't strike.
            report.error = f"{type(exc).__name__}: {exc}"
            if not self._unreadable:     # once per outage, not every check
                self._unreadable = True
                logger.warning(f"Reconciliation: positions can't be read ({report.error})")
            self.last_report = report
            return report

        if self._unreadable:
            self._unreadable = False
            logger.info("Reconciliation: positions can be read again")

        if report.diffs:
            self._strikes += 1
            if self._strikes >= self._confirm and not self._alerted:
                self._alerted = True
                reason = "reconciliation mismatch: " + "; ".join(report.issues())
                logger.critical(reason)
                if self._on_mismatch is not None:
                    self._on_mismatch(reason)
        else:
            self._strikes = 0
            self._alerted = False
        self.last_report = report
        return report

    def accept_current(self) -> None:
        """Operator says the broker is right: take current differences as the new baseline."""
        try:
            diffs = diff_positions(self._expected(),
                                   signed_positions(self._broker.get_positions()))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"Could not re-baseline reconciliation: {exc}")
            return
        self._baseline = {d.symbol: d.difference for d in diffs}
        self._strikes = 0
        self._alerted = False

    def state(self) -> dict[str, Any]:
        r = self.last_report
        return {
            "ok": None if r is None else r.ok,
            "checked_at": None if r is None else r.checked_at,
            "issues": [] if r is None else r.issues(),
            "baseline_symbols": sorted(self._baseline),
        }
