package com.devalfie.tradingai.data

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

/**
 * GET /api/v1/forward: is the engine making more than cash or a share fund would, in pounds?
 * Returns are fractions (0.01 = 1%) since [first]. The server words the verdict.
 */
@Serializable
data class ForwardDto(
    val status: String,
    val headline: String,
    val detail: String,
    val days: Int = 0,
    @SerialName("min_days") val minDays: Int = 40,
    @SerialName("proof_days") val proofDays: Int = 252,
    val trades: Int = 0,
    val missed: Int = 0,
    val late: Int = 0,
    @SerialName("chain_ok") val chainOk: Boolean = true,
    val first: String? = null,
    val last: String? = null,
    val sources: List<String> = emptyList(),
    val comparisons: List<ForwardComparisonDto> = emptyList(),
    val points: List<ForwardPointDto> = emptyList(),
    @SerialName("as_of") val asOf: String,
)

@Serializable
data class ForwardComparisonDto(
    val key: String, // "cash", "fund" or "mix"
    val label: String,
    val engine: Double,
    val other: Double,
    @SerialName("gap_low") val gapLow: Double? = null,
    @SerialName("gap_high") val gapHigh: Double? = null,
    val state: String,
    val sentence: String,
)

@Serializable
data class ForwardPointDto(val day: String, val engine: Double, val cash: Double, val fund: Double, val mix: Double)
