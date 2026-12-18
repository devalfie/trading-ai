"""
trading_ai.explainability.explainer
=====================================
Human-readable trade explanation generator.

Every trade the system takes is accompanied by a structured explanation
covering: direction, confidence, contributing signals, risk parameters,
and the regime context.

This output is displayed in the dashboard, logged to file, and can be
sent as an alert (email / Slack / Telegram).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from trading_ai.core.models import Order, OrderSide, Signal, SignalDirection
from trading_ai.risk.risk_manager import RiskCheckResult


@dataclass(frozen=True)
class TradeExplanation:
    """Structured explanation for a single trade."""
    symbol:        str
    direction:     str    # "BUY" | "SELL" | "CLOSE"
    confidence:    float
    regime:        str
    components:    list[str]     # one line per contributing signal
    risk_params:   dict[str, str]
    summary:       str           # one-sentence human-readable summary
    full_text:     str           # multi-line dashboard display
    timestamp:     datetime


class TradeExplainer:
    """Generates human-readable explanations for trades."""

    DIRECTION_EMOJIS = {
        "BUY":   "🟢",
        "SELL":  "🔴",
        "CLOSE": "⬛",
    }

    REGIME_EMOJIS = {
        "trending_bull":  "🐂",
        "trending_bear":  "🐻",
        "sideways":       "➡️",
        "high_volatility": "⚡",
        "low_volatility": "😴",
        "unknown":        "❓",
    }

    def explain(
        self,
        signal:      Signal,
        order:       Order,
        risk_result: RiskCheckResult,
    ) -> str:
        """
        Generate a multi-line trade explanation string.

        This is the text shown in the dashboard and logs.
        """
        direction_str = (
            "BUY"  if order.side == OrderSide.BUY
            else "SELL"
        )
        d_emoji = self.DIRECTION_EMOJIS.get(direction_str, "")
        r_emoji = self.REGIME_EMOJIS.get(signal.regime.value, "")

        lines = [
            f"{'─' * 52}",
            f"  {d_emoji}  {direction_str} {signal.symbol}",
            f"{'─' * 52}",
            f"  Confidence  : {signal.confidence:.0%}",
            f"  Regime      : {r_emoji} {signal.regime.value.replace('_', ' ').title()}",
        ]

        if signal.entry_price:
            lines.append(f"  Entry Price : {signal.entry_price:.4f}")
        if signal.stop_loss:
            lines.append(f"  Stop Loss   : {signal.stop_loss:.4f}")
        if signal.take_profit:
            lines.append(f"  Take Profit : {signal.take_profit:.4f}")
        if signal.risk_reward:
            lines.append(f"  Risk/Reward : {signal.risk_reward:.1f}:1")

        lines.append(f"  Quantity    : {order.quantity:.4f}")

        if risk_result.adjustments:
            lines.append(f"  ⚠ Adjustments:")
            for k, v in risk_result.adjustments.items():
                lines.append(f"    {k}: {v}")

        lines.append("")
        lines.append("  Contributing signals:")

        for comp in signal.components:
            arrow = {
                SignalDirection.LONG:    "↑",
                SignalDirection.SHORT:   "↓",
                SignalDirection.NEUTRAL: "→",
                SignalDirection.CLOSE:   "✕",
            }.get(comp.direction, "→")
            bar_len = int(comp.confidence * 10)
            bar     = "█" * bar_len + "░" * (10 - bar_len)
            lines.append(
                f"    {arrow} [{bar}] {comp.confidence:.0%} "
                f"{comp.source}"
            )
            lines.append(f"       {comp.rationale}")

        lines.append(f"{'─' * 52}")

        return "\n".join(lines)

    def short_summary(self, signal: Signal) -> str:
        """One-line summary for alerts and logs."""
        emoji = "🟢" if signal.direction == SignalDirection.LONG else "🔴"
        rr    = f"RR={signal.risk_reward:.1f}" if signal.risk_reward else ""
        return (
            f"{emoji} {signal.direction.value.upper()} {signal.symbol} "
            f"| conf={signal.confidence:.0%} "
            f"| {signal.regime.value} "
            f"| {rr}"
        )

    def as_dict(self, signal: Signal, order: Order) -> dict:
        """Serialize explanation as a dict (for JSON APIs, logging, alerts)."""
        return {
            "symbol":      signal.symbol,
            "direction":   order.side.value,
            "confidence":  round(signal.confidence, 3),
            "regime":      signal.regime.value,
            "quantity":    order.quantity,
            "entry_price": signal.entry_price,
            "stop_loss":   signal.stop_loss,
            "take_profit": signal.take_profit,
            "risk_reward": signal.risk_reward,
            "components":  [
                {
                    "source":     c.source,
                    "direction":  c.direction.value,
                    "confidence": round(c.confidence, 3),
                    "rationale":  c.rationale,
                }
                for c in signal.components
            ],
            "timestamp": signal.timestamp.isoformat(),
        }
