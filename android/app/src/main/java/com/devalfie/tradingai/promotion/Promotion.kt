package com.devalfie.tradingai.promotion

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

/*
 * Strategy promotion, contract v1.4 (docs/mobile-api.md "Strategy promotion"):
 * GET /api/v1/strategies, GET /strategies/{id}/gates, POST /strategies/{id}/promotion/
 * request|approve|reject. Approve and reject echo to_stage as the confirmation; errors carry
 * an X-Error-Code header (gates_not_met, confirm_mismatch, stale_request). Decoded
 * leniently; a 404 (no database on the server) hides the screen.
 */

/** Lifecycle order. Unknown stages from a newer server sort last and still display. */
val STAGES = listOf("research", "shadow", "paper", "live-small", "live-full")

fun stageLabel(stage: String?): String = when (stage) {
    "research" -> "Research"
    "shadow" -> "Shadow"
    "paper" -> "Paper"
    "live-small" -> "Live (small)"
    "live-full" -> "Live (full)"
    null -> "-"
    else -> stage.replaceFirstChar { it.uppercase() }
}

/** Steps that move real money get an extra typed confirmation. */
fun isLive(stage: String?): Boolean = stage?.startsWith("live") == true

@Serializable
data class StrategiesDto(val strategies: List<StrategyDto> = emptyList())

@Serializable
data class StrategyDto(
    val id: String,
    val name: String = id,
    val kind: String? = null,
    val stage: String,
    /** The server's own wording for the stage, when given. */
    @SerialName("stage_label") val stageLabel: String? = null,
    @SerialName("entered_at") val enteredAt: String? = null,
    /** False when the strategy is in the ledger but not in the running configuration. */
    val configured: Boolean = true,
    @SerialName("next_stage") val nextStage: String? = null,
    /** Share of the account this stage may use (0.05 = 5%), when capped. */
    @SerialName("capital_cap") val capitalCap: Double? = null,
    @SerialName("gates_passed") val gatesPassed: Int? = null,
    @SerialName("gates_total") val gatesTotal: Int? = null,
    val request: PromotionRequestDto? = null,
)

@Serializable
data class GatesDto(
    @SerialName("strategy_id") val strategyId: String,
    val stage: String,
    @SerialName("next_stage") val nextStage: String? = null,
    val gates: List<GateDto> = emptyList(),
    val ready: Boolean = false,
)

@Serializable
data class GateDto(
    val name: String,
    val label: String = name,
    val value: Double? = null,
    val required: Double? = null,
    /** "gte" (value must be at least required) or "lte" (at most). */
    val comparison: String = "gte",
    val unit: String = "number",       // "number" | "ratio" | "days" | "count"
    val passed: Boolean = false,
    val note: String? = null,
)

@Serializable
data class PromotionRequestDto(
    @SerialName("request_id") val requestId: String,
    @SerialName("from_stage") val fromStage: String,
    @SerialName("to_stage") val toStage: String,
    val status: String = "pending",    // pending | approved | rejected | expired | superseded
    @SerialName("requested_at") val requestedAt: String? = null,
    @SerialName("requested_by") val requestedBy: String? = null,
    @SerialName("expires_at") val expiresAt: String? = null,
    val reason: String? = null,
)

@Serializable
data class PromotionDecisionBody(
    @SerialName("request_id") val requestId: String,
    /** The stage being approved, typed back so a stale screen can't approve the wrong step. */
    @SerialName("to_stage") val toStage: String,
    val reason: String? = null,
)

/** Needs the control scope for writes. Reads work with the read scope. */
interface PromotionApi {
    /** Null when the server has no promotion gates yet (404). */
    suspend fun strategies(): List<StrategyDto>?
    suspend fun gates(strategyId: String): GatesDto?
    suspend fun requestPromotion(strategyId: String): PromotionRequestDto
    suspend fun approve(strategyId: String, request: PromotionRequestDto): StrategyDto
    suspend fun reject(strategyId: String, request: PromotionRequestDto, reason: String): StrategyDto
}

object PromotionText {
    fun gateValue(g: GateDto, v: Double?): String = when {
        v == null -> "-"
        g.unit == "ratio" -> String.format(java.util.Locale.ROOT, "%.1f%%", v * 100)
        g.unit == "days" -> "${v.toLong()} days"
        g.unit == "count" -> v.toLong().toString()
        else -> String.format(java.util.Locale.ROOT, "%.2f", v)
    }

    fun gateLine(g: GateDto): String {
        val need = if (g.comparison == "lte") "at most" else "at least"
        return "${gateValue(g, g.value)} (needs $need ${gateValue(g, g.required)})"
    }

    fun progress(s: StrategyDto): String? {
        val p = s.gatesPassed ?: return null
        val t = s.gatesTotal ?: return null
        return "$p of $t gates passed"
    }

    /** Words the owner must type to approve a step into live trading. */
    fun liveConfirmWord(toStage: String): String = if (toStage == "live-full") "LIVE FULL" else "LIVE"
}
