"""
trading_ai.explainability.plain
===============================
Plain-words trade explanations for the phone's "Why?" screen.

:class:`~trading_ai.explainability.explainer.TradeExplainer` builds a dashboard
block full of emojis, arrows and bar glyphs. This module builds the same facts
as short English sentences and a small JSON-friendly dict, with no emoji and
no control characters, so the app can show it as-is and a screen reader can
read it aloud.

Entry points:

* :func:`explain_entry` (signal, order, risk result) -> dict, saved once when
  the order is sent (see :mod:`trading_ai.storage.explanations`).
* :func:`describe_exit` (close-order notes) -> ``{"kind", "text"}``, worked out
  when the explanation is read, from the order that closed the trade.
* :func:`clean_text` strips emoji and control characters from any string.

A saved explanation is capped at :data:`MAX_COMPONENTS` reasons and
:data:`MAX_BYTES` of JSON (longest texts are shortened first, then the weakest
reasons dropped).
"""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any

from trading_ai.core.models import Order, OrderSide, Signal, SignalDirection
from trading_ai.risk.risk_manager import RiskCheckResult

FORMAT_VERSION = 1
MAX_COMPONENTS = 20
MAX_BYTES = 4096
_MAX_REASON_CHARS = 160

_REGIME_LABELS = {
    "trending_bull": "The market was trending up",
    "trending_bear": "The market was trending down",
    "sideways": "The market was moving sideways",
    "high_volatility": "Prices were swinging more than usual",
    "low_volatility": "Prices were unusually calm",
    "unknown": "The market's mood was unclear",
}

_DIRECTION_WORDS = {
    SignalDirection.LONG: "up",
    SignalDirection.SHORT: "down",
    SignalDirection.NEUTRAL: "neutral",
    SignalDirection.CLOSE: "close",
}

# Zero-width joiner, variation selectors and the BOM/word joiner live in
# categories we would otherwise keep, so remove them by code point.
_INVISIBLE = re.compile("[\u200b-\u200f\u2028-\u202f\u2060-\u206f\ufe00-\ufe0f\ufeff]")
_SPACES = re.compile(r"\s+")


def _dropped(ch: str) -> bool:
    cat = unicodedata.category(ch)
    return (
        cat[0] == "C"                          # control, format, private use, unassigned
        or cat in ("So", "Sk")                 # emoji, pictographs, box and bar glyphs
        or (cat == "Sm" and ord(ch) > 0x7E)    # arrows and other non-ASCII math
        or 0x1F000 <= ord(ch) <= 0x1FAFF       # emoji blocks, whatever their category
    )


def clean_text(value: object, limit: int | None = None) -> str:
    """
    Return ``value`` as one line of plain text: no emoji, pictographs, box or
    bar glyphs, arrows, control or format characters; whitespace collapsed.
    Letters in any language, digits, punctuation and currency signs are kept.
    """
    text = unicodedata.normalize("NFC", str(value))
    text = _INVISIBLE.sub("", text)
    out = []
    for ch in text:
        if ch in "\t\n\r":
            out.append(" ")
        elif not _dropped(ch):
            out.append(ch)
    text = _SPACES.sub(" ", "".join(out)).strip()
    if limit is not None and len(text) > limit:
        text = text[: max(limit - 3, 0)].rstrip() + "..."
    return text


def confidence_label(confidence: float) -> str:
    if confidence >= 0.7:
        return "high"
    if confidence >= 0.4:
        return "medium"
    return "low"


def _price(value: float | None) -> str:
    if value is None:
        return ""
    return f"{value:,.2f}" if abs(value) >= 1 else f"{value:.4f}"


def _qty(value: float) -> str:
    return f"{value:g}"


def _is_short_entry(signal: Signal, order: Order) -> bool:
    return order.side == OrderSide.SELL and signal.direction == SignalDirection.SHORT


def _headline(signal: Signal, order: Order, agreeing: int, total: int) -> str:
    short = _is_short_entry(signal, order)
    if order.side == OrderSide.BUY:
        verb, way = "Bought", "up"
    elif short:
        verb, way = "Sold short", "down"
    else:
        verb, way = "Sold", "down"
    pct = f"{signal.confidence:.0%}"
    if total:
        why = f"{agreeing} of {total} signals pointed {way}"
    else:
        why = f"the model expected the price to go {way}"
    return f"{verb} {_qty(order.quantity)} {signal.symbol} because {why} ({pct} confidence)."


def _risk_sentences(signal: Signal, order: Order, risk_result: RiskCheckResult | None) -> list[str]:
    long = order.side == OrderSide.BUY
    stop = order.stop_loss if order.stop_loss is not None else signal.stop_loss
    target = order.take_profit if order.take_profit is not None else signal.take_profit
    lines: list[str] = []
    if signal.entry_price:
        lines.append(f"Entered near {_price(signal.entry_price)}.")
    if stop:
        move = "falls" if long else "rises"
        lines.append(f"If the price {move} to {_price(stop)}, the position is closed to limit the loss.")
    if target:
        move = "reaches" if long else "drops to"
        lines.append(f"If the price {move} {_price(target)}, the position is closed to take the profit.")
    if signal.risk_reward:
        lines.append(f"The possible gain was about {signal.risk_reward:.1f} times the possible loss.")
    if risk_result is not None and risk_result.adjustments:
        lines.append("The risk manager changed the order: " + "; ".join(
            f"{clean_text(k)} {clean_text(v)}" for k, v in risk_result.adjustments.items()) + ".")
    return lines


def explain_entry(
    signal: Signal,
    order: Order,
    risk_result: RiskCheckResult | None = None,
) -> dict[str, Any]:
    """
    Plain-words explanation of why ``order`` was placed. JSON-serialisable,
    at most :data:`MAX_BYTES` once encoded. The API shape is
    ``ExplanationOut`` in :mod:`trading_ai.api.explanations`.
    """
    components = sorted(signal.components, key=lambda c: c.confidence, reverse=True)
    want = SignalDirection.LONG if order.side == OrderSide.BUY else SignalDirection.SHORT
    agreeing = sum(1 for c in components if c.direction == want)
    reasons = [
        {
            "source": clean_text(c.source, 60),
            "direction": _DIRECTION_WORDS.get(c.direction, "neutral"),
            "strength": round(float(c.confidence), 3),
            "text": clean_text(c.rationale, _MAX_REASON_CHARS),
        }
        for c in components[:MAX_COMPONENTS]
    ]
    adjustments = (
        [f"{clean_text(k)}: {clean_text(v)}" for k, v in risk_result.adjustments.items()]
        if risk_result is not None else []
    )
    regime = signal.regime.value
    data: dict[str, Any] = {
        "format": FORMAT_VERSION,
        "symbol": clean_text(signal.symbol, 32),
        "side": order.side.value,
        "action": ("buy" if order.side == OrderSide.BUY
                   else "sell_short" if _is_short_entry(signal, order) else "sell"),
        "headline": clean_text(_headline(signal, order, agreeing, len(components))),
        "confidence": round(float(signal.confidence), 3),
        "confidence_label": confidence_label(signal.confidence),
        "regime": regime,
        "regime_text": _REGIME_LABELS.get(regime, _REGIME_LABELS["unknown"]) + ".",
        "reasons": reasons,
        "risk": {
            "quantity": order.quantity,
            "entry_price": signal.entry_price,
            "stop_loss": order.stop_loss if order.stop_loss is not None else signal.stop_loss,
            "take_profit": order.take_profit if order.take_profit is not None else signal.take_profit,
            "risk_reward": signal.risk_reward,
            "adjustments": adjustments,
        },
        "risk_text": [clean_text(s) for s in _risk_sentences(signal, order, risk_result)],
        "strategy_id": order.strategy_id,
        "signal_at": signal.timestamp.isoformat(),
    }
    return fit(data)


def _size(data: dict[str, Any]) -> int:
    return len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def fit(data: dict[str, Any], max_bytes: int = MAX_BYTES) -> dict[str, Any]:
    """Shrink ``data`` in place until it encodes to at most ``max_bytes``."""
    if _size(data) <= max_bytes:
        return data
    for r in data.get("reasons", []):
        r["text"] = clean_text(r["text"], 60)
    while _size(data) > max_bytes and data.get("reasons"):
        data["reasons"].pop()  # sorted strongest first, so the weakest go
    if _size(data) > max_bytes:
        data["risk"]["adjustments"] = data["risk"]["adjustments"][:3]
        data["risk_text"] = [clean_text(s, 120) for s in data["risk_text"]]
    return data


# ── Exits ─────────────────────────────────────────────────────

_EXIT_TEXT = {
    "stop": "Closed because the price hit the stop-loss, which limits the loss.",
    "target": "Closed because the price reached the profit target.",
    "signal": "Closed because the signals turned the other way.",
    "kill": "Closed by the kill switch, which closes every position at once.",
    "manual": "Closed by hand.",
    "unknown": "Closed for a reason that was not recorded.",
}


def exit_kind(notes: str | None) -> str:
    """Map the notes on a closing order to stop | target | signal | kill | manual | unknown."""
    n = (notes or "").lower()
    if "stop-loss" in n or "stop loss" in n or "trailing" in n:
        return "stop"
    if "take-profit" in n or "take profit" in n or "target" in n:
        return "target"
    if "reversal" in n or "signal" in n:
        return "signal"
    if "close_all" in n or "kill" in n or "emergency" in n or "circuit breaker" in n:
        return "kill"
    if "position close" in n or "manual" in n:
        return "manual"
    return "unknown"


def describe_exit(notes: str | None) -> dict[str, str]:
    """``{"kind": ..., "text": ...}`` for the order that closed a trade."""
    kind = exit_kind(notes)
    return {"kind": kind, "text": _EXIT_TEXT[kind]}
