package com.devalfie.tradingai.controls

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import java.math.BigDecimal
import java.math.RoundingMode
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.util.Locale

/** GET /api/v1/controls/limits: hard limits the phone may adjust within the server's ceilings. */
@Serializable
data class LimitsDto(
    val limits: List<LimitDto> = emptyList(),
    @SerialName("loosen_delay_minutes") val loosenDelayMinutes: Int = 60,
)

@Serializable
data class LimitDto(
    val field: String,
    val label: String,
    val unit: String,            // "money" | "ratio" | "count"
    val description: String = "",
    val ceiling: Double,
    val value: Double,
    val pending: PendingDto? = null,
)

@Serializable
data class PendingDto(
    val value: Double,
    @SerialName("effective_at") val effectiveAt: String? = null,
    @SerialName("requested_by") val requestedBy: String? = null,
)

@Serializable
data class LimitChangesBody(val changes: Map<String, Double>)

@Serializable
data class LimitChangeDto(
    val field: String,
    val old: Double,
    val new: Double,
    val state: String,           // "applied" | "pending" | "unchanged"
    @SerialName("effective_at") val effectiveAt: String? = null,
)

@Serializable
data class LimitChangesDto(val changes: List<LimitChangeDto> = emptyList(), val limits: List<LimitDto> = emptyList())

/** What a proposed value would do. Loosening needs biometrics and waits on the server. */
enum class ChangeKind { Tighten, Loosen, Unchanged }

sealed interface ParsedLimit {
    data class Ok(val value: Double, val kind: ChangeKind) : ParsedLimit
    data class Invalid(val reason: String) : ParsedLimit
}

/**
 * Display and input rules. Ratios are shown and typed as percentages ("3" = 3% = 0.03),
 * money as plain numbers in account currency, counts as whole numbers.
 */
object LimitRules {
    fun display(limit: LimitDto, value: Double = limit.value, currency: String = "USD"): String = when (limit.unit) {
        "ratio" -> percent(value)
        "count" -> value.toLong().toString()
        else -> com.devalfie.tradingai.data.Format.money(value, currency, Locale.UK)
    }

    /** The value as typed in the edit field (no currency sign, percent without "%"). */
    fun editText(limit: LimitDto): String = when (limit.unit) {
        "ratio" -> plain(limit.value * 100)
        "count" -> limit.value.toLong().toString()
        else -> plain(limit.value)
    }

    fun inputSuffix(limit: LimitDto): String = when (limit.unit) {
        "ratio" -> "%"
        "count" -> ""
        else -> ""
    }

    fun parse(limit: LimitDto, text: String): ParsedLimit {
        val cleaned = text.trim().removeSuffix("%").replace(",", "").replace(" ", "")
        val number = cleaned.toBigDecimalOrNull() ?: return ParsedLimit.Invalid("Enter a number.")
        if (number.signum() <= 0) return ParsedLimit.Invalid("Must be more than zero.")
        val value = when (limit.unit) {
            "ratio" -> number.divide(BigDecimal(100)).toDouble()
            "count" -> {
                if (number.stripTrailingZeros().scale() > 0) return ParsedLimit.Invalid("Use a whole number.")
                number.toDouble()
            }
            else -> number.setScale(2, RoundingMode.HALF_UP).toDouble()
        }
        if (limit.unit == "ratio" && limit.field != "max_gross_exposure" && value >= 1.0) {
            return ParsedLimit.Invalid("Must be below 100%.")
        }
        if (value > limit.ceiling + 1e-9) {
            return ParsedLimit.Invalid("The server allows at most ${display(limit, limit.ceiling)}. Raise it in the server's .env file.")
        }
        val kind = when {
            same(value, limit.value) && limit.pending == null -> ChangeKind.Unchanged
            value <= limit.value + 1e-9 -> ChangeKind.Tighten
            else -> ChangeKind.Loosen
        }
        return ParsedLimit.Ok(value, kind)
    }

    /** "in 59 min" / "at 14:05" for a pending loosen. */
    fun pendingLabel(effectiveAt: String?, now: Instant = Instant.now(), zone: ZoneId = ZoneId.systemDefault()): String {
        val at = effectiveAt?.let { runCatching { Instant.parse(it) }.getOrNull() } ?: return "soon"
        val minutes = java.time.Duration.between(now, at).toMinutes()
        return when {
            minutes <= 0 -> "any moment now"
            minutes < 90 -> "in $minutes min"
            else -> "at " + DateTimeFormatter.ofPattern("HH:mm").withZone(zone).format(at)
        }
    }

    private fun same(a: Double, b: Double) = kotlin.math.abs(a - b) < 1e-9

    private fun percent(v: Double): String = plain(v * 100) + "%"

    private fun plain(v: Double): String =
        BigDecimal(v).setScale(4, RoundingMode.HALF_UP).stripTrailingZeros().toPlainString()
}
