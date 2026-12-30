"""
trading_ai.notify.subscriber
============================
Turn engine activity into concise phone alerts.

Wiring (done once at startup)::

    from trading_ai.notify import attach_notifier, notifier_from_env
    notifier = notifier_from_env()            # None when alerts aren't configured
    if notifier is not None:
        attach_notifier(engine, notifier)
        if funding is not None:
            attach_funding_notifier(funding, notifier)

Every engine event worth knowing about already passes through
``engine.activity`` (fills via the event bus, blocked orders, exits, pauses,
kills, breaker trips, settled funding), so the subscriber listens there and
does not touch the engine's own code.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any

from loguru import logger

from trading_ai.notify.background import BackgroundNotifier
from trading_ai.notify.base import Alert, Notifier, Priority
from trading_ai.notify.ntfy import NtfyNotifier

if TYPE_CHECKING:
    from trading_ai.engine.activity import Activity

# Activity kinds that produce alerts by default. Signals are too chatty.
DEFAULT_KINDS: frozenset[str] = frozenset({
    "order", "blocked", "breaker", "exit", "pause", "resume", "kill",
    "funding", "reconciliation", "error", "data_outage", "split",
    "backup_data",
})

_RANK: dict[str, int] = {"min": 1, "low": 2, "default": 3, "high": 4, "urgent": 5}


class NotifyingSubscriber:
    """
    Maps :class:`~trading_ai.engine.activity.Activity` entries to
    :class:`Alert` objects and hands them to a notifier. Never raises.
    """

    def __init__(self, notifier: Notifier, kinds: Iterable[str] = DEFAULT_KINDS,
                 title_prefix: str = "") -> None:
        self.notifier = notifier
        self.kinds = frozenset(kinds)
        self.title_prefix = title_prefix

    def on_activity(self, item: Activity) -> None:
        try:
            alert = self.to_alert(item)
            if alert is not None:
                self.notifier.send(alert)
        except Exception as exc:  # noqa: BLE001 — alerts must never break the engine
            logger.warning(f"notify: could not build/send alert for {item.kind}: {exc}")

    # ── mapping ─────────────────────────────────────────────

    def to_alert(self, item: Activity) -> Alert | None:
        if item.kind not in self.kinds:
            return None
        built = self._build(item)
        if built is None:
            return None
        title, priority, tags = built
        # Never let a critical activity go out quietly.
        if item.level == "critical" and _RANK[priority] < _RANK["high"]:
            priority = "high"
        return Alert(title=self.title_prefix + title, message=item.message,
                     priority=priority, tags=tags, kind=item.kind,
                     data={"activity_id": item.id, "symbol": item.symbol})

    def _build(self, item: Activity) -> tuple[str, Priority, tuple[str, ...]] | None:
        kind, msg, data = item.kind, item.message, item.data
        if kind == "order":
            status = str(data.get("status", ""))
            side = str(data.get("side", "")).lower()
            sym = item.symbol or "order"
            if status == "filled":
                verb = "Bought" if side == "buy" else "Sold" if side == "sell" else "Filled"
                tag = "chart_with_upwards_trend" if side == "buy" else "chart_with_downwards_trend"
                return f"{verb} {sym}", "default", (tag,)
            if status == "partial":
                return f"Partly filled {sym}", "low", ("hourglass",)
            if status == "rejected":
                return f"Order rejected: {sym}", "high", ("warning",)
            return None  # pending / submitted / cancelled / expired: not worth a buzz
        if kind == "blocked":
            return f"Order blocked{_on(item.symbol)}", "default", ("no_entry",)
        if kind == "breaker":
            if item.level == "critical":
                return "Circuit breaker tripped", "urgent", ("rotating_light",)
            return "Risk limit breached", "high", ("warning",)
        if kind == "exit":
            return f"Protective exit{_on(item.symbol)}", "high", ("shield",)
        if kind == "pause":
            low = msg.lower()
            if "kill" in low or "circuit breaker" in low:
                return None  # the kill / breaker alert already covered it
            if "reconcil" in low:
                return "Reconciliation mismatch: trading paused", "urgent", ("rotating_light",)
            return "Trading paused", "high", ("pause_button",)
        if kind == "resume":
            return "Trading resumed", "default", ("arrow_forward",)
        if kind == "kill":
            if "could not close" in msg:
                return "KILL SWITCH: still holding positions", "urgent", ("skull", "rotating_light")
            if "finished" in msg and item.level != "critical":
                return "Kill switch finished", "high", ("white_check_mark",)
            return "KILL SWITCH: closing all positions", "urgent", ("skull", "rotating_light")
        if kind == "funding":
            return "Funding settled", "high", ("moneybag",)
        if kind == "reconciliation":
            return "Reconciliation mismatch", "urgent", ("rotating_light",)
        if kind == "split":
            return f"Stock split{_on(item.symbol)}", "default", ("scissors",)
        if kind == "backup_data":
            return f"Backup price source{_on(item.symbol)}", "default", ("electric_plug",)
        if kind == "data_outage":
            if item.level == "critical":
                if not item.symbol:
                    title = "Price data is down"
                elif "stop-loss" in msg:
                    title = "Stop-loss not being checked"
                else:
                    title = f"No price data{_on(item.symbol)}"
                return title, "urgent", ("rotating_light",)
            return "Price data is back", "default", ("white_check_mark",)
        if kind == "error":
            if item.level == "critical" and msg.startswith("Could not close"):
                return f"Could not sell{_on(item.symbol)}", "urgent", ("rotating_light",)
            return "Engine error", "default", ("x",)
        return item.kind.capitalize(), "default", ()


def _on(symbol: str | None) -> str:
    return f": {symbol}" if symbol else ""


# ── wiring helpers ───────────────────────────────────────────

def attach_notifier(engine: Any, notifier: Notifier, *, background: bool = True,
                    kinds: Iterable[str] = DEFAULT_KINDS) -> Callable[[], None]:
    """
    Send an alert for each notable entry recorded in ``engine.activity``.

    ``background=True`` delivers on a worker thread (recommended: a slow
    server then never delays a trading cycle); pass an already-wrapped
    :class:`BackgroundNotifier` or ``background=False`` to skip that.
    Returns a function that detaches the subscriber again.
    """
    if background and not isinstance(notifier, BackgroundNotifier):
        notifier = BackgroundNotifier(notifier)
    prefix = "[paper] " if getattr(engine, "paper_mode", False) else ""
    subscriber = NotifyingSubscriber(notifier, kinds=kinds, title_prefix=prefix)
    log = engine.activity
    original = log.record

    # ActivityLog.record is the single funnel for activity (its own event-bus
    # handler calls self.record too), so wrapping it on this instance sees
    # everything without changing engine code.
    def record(*args: Any, **kwargs: Any) -> Activity:
        item: Activity = original(*args, **kwargs)
        subscriber.on_activity(item)
        return item

    log.record = record

    def detach() -> None:
        if log.record is record:
            log.record = original

    return detach


def attach_funding_notifier(service: Any, notifier: Notifier) -> Callable[[], None]:
    """
    Alert when a deposit or withdrawal is requested, confirmed or cancelled
    (settlements already alert through engine activity). A withdrawal request
    you didn't make is the first sign of a stolen funding token.
    """
    originals: dict[str, Callable[..., Any]] = {}

    def wrap(name: str, title: str, priority: Priority) -> None:
        fn = getattr(service, name, None)
        if fn is None:
            return
        originals[name] = fn

        def wrapped(*args: Any, **kwargs: Any) -> Any:
            result = fn(*args, **kwargs)
            try:
                transfer = result[0] if isinstance(result, tuple) else result
                notifier.send(_transfer_alert(transfer, title, priority))
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"notify: funding alert failed: {exc}")
            return result

        setattr(service, name, wrapped)

    wrap("request", "requested", "high")
    wrap("confirm", "confirmed", "high")
    wrap("cancel", "cancelled", "default")

    def detach() -> None:
        for name in originals:
            # Drop the instance override so the class method shows through again.
            with contextlib.suppress(AttributeError):
                delattr(service, name)

    return detach


def _transfer_alert(t: Any, verb: str, priority: Priority) -> Alert:
    direction = str(getattr(t.direction, "value", t.direction)).lower()
    amount = t.amount_cents / 100.0
    via = getattr(t, "requested_via", "") or ""
    return Alert(
        title=f"{direction.capitalize()} {verb}",
        message=f"{direction.capitalize()} of {amount:,.2f} {t.currency} {verb}"
                + (f" (via {via})" if via else "") + f". Ref {t.transfer_id[:8]}.",
        priority=priority, tags=("moneybag",), kind="funding",
        data={"transfer_id": t.transfer_id},
    )


def notifier_from_env() -> Notifier | None:
    """Background-delivering ntfy notifier from ``TRADING_NOTIFY_*``, or None if unset."""
    ntfy = NtfyNotifier.from_env()
    return None if ntfy is None else BackgroundNotifier(ntfy)
