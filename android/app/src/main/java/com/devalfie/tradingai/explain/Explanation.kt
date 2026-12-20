package com.devalfie.tradingai.explain

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

/*
 * Why a trade happened (phase 2 W4). Contract: /mnt/project-files/api/explanations-contract.md,
 * GET /api/v1/trades/{trade_id}/explanation and GET /api/v1/orders/{client_id}/explanation.
 * All text is plain English from the server and is shown as-is.
 */

@Serializable
data class Explanation(
    @SerialName("explanation_id") val explanationId: String,
    @SerialName("trade_id") val tradeId: String? = null,
    @SerialName("order_id") val orderId: String? = null,
    @SerialName("created_at") val createdAt: String? = null,
    val format: Int = 1,
    val symbol: String,
    val side: String,
    val action: String = side, // buy | sell | sell_short
    val headline: String,
    val confidence: Double = 0.0,
    @SerialName("confidence_label") val confidenceLabel: String = "low",
    val regime: String? = null,
    @SerialName("regime_text") val regimeText: String? = null,
    val reasons: List<Reason> = emptyList(),
    val risk: RiskSizing? = null,
    @SerialName("risk_text") val riskText: List<String> = emptyList(),
    @SerialName("strategy_id") val strategyId: String? = null,
    @SerialName("signal_at") val signalAt: String? = null,
    val exit: ExitReason? = null,
)

@Serializable
data class Reason(
    val source: String,
    val direction: String = "neutral", // up | down | neutral | close
    val strength: Double = 0.0, // 0..1
    val text: String,
)

@Serializable
data class RiskSizing(
    val quantity: Double = 0.0,
    @SerialName("entry_price") val entryPrice: Double? = null,
    @SerialName("stop_loss") val stopLoss: Double? = null,
    @SerialName("take_profit") val takeProfit: Double? = null,
    @SerialName("risk_reward") val riskReward: Double? = null,
    val adjustments: List<String> = emptyList(),
)

@Serializable
data class ExitReason(
    val kind: String = "unknown", // stop | target | signal | kill | manual | unknown
    val text: String,
    val price: Double? = null,
    val at: String? = null,
    @SerialName("net_pnl") val netPnl: Double? = null,
)

/** Small display helpers, unit tested. */
object ExplainText {
    fun direction(d: String): String = when (d) {
        "up" -> "↑ up"
        "down" -> "↓ down"
        "close" -> "close"
        else -> "– neutral"
    }

    fun exitTitle(kind: String): String = when (kind) {
        "stop" -> "Stopped out"
        "target" -> "Target reached"
        "signal" -> "Signal changed"
        "kill" -> "Kill switch"
        "manual" -> "Closed by hand"
        else -> "Closed"
    }

    /** Bar width for a reason's strength, clamped so bad data can't break the layout. */
    fun strengthFraction(s: Double): Float = s.coerceIn(0.0, 1.0).toFloat()

    fun confidence(e: Explanation): String =
        "${(e.confidence.coerceIn(0.0, 1.0) * 100).toInt()}% (${e.confidenceLabel})"
}

/** What the "Why?" sheet is showing. */
sealed interface WhyState {
    data object Loading : WhyState
    data class Loaded(val explanation: Explanation) : WhyState
    data object NotSaved : WhyState
    data class Failed(val message: String) : WhyState
}
