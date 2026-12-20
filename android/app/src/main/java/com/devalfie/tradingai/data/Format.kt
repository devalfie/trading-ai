package com.devalfie.tradingai.data

import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.doubleOrNull
import java.text.NumberFormat
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.time.format.FormatStyle
import java.util.Currency
import java.util.Locale

object Format {
    fun money(value: Double, currency: String = "USD", locale: Locale = Locale.getDefault()): String =
        NumberFormat.getCurrencyInstance(locale).apply {
            this.currency = Currency.getInstance(currency)
        }.format(value)

    /** Money with an explicit sign, for profit and loss: "+$12.00" / "-$3.50". */
    fun signedMoney(value: Double, currency: String = "USD", locale: Locale = Locale.getDefault()): String {
        val abs = money(kotlin.math.abs(value), currency, locale)
        return if (value < 0) "-$abs" else "+$abs"
    }

    fun percent(fraction: Double): String = String.format(Locale.ROOT, "%+.2f%%", fraction * 100)

    /** Unsigned percentage for rates and shares: 0.57 → "57.0%". */
    fun plainPercent(fraction: Double): String = String.format(Locale.ROOT, "%.1f%%", fraction * 100)

    /** Ratios such as Sharpe or profit factor: two decimals. */
    /** "12.4 MB" (decimal units, as Android's own storage screens show). */
    fun bytes(n: Long): String = when {
        n >= 1_000_000 -> String.format(Locale.ROOT, "%.1f MB", n / 1_000_000.0)
        n >= 1_000 -> String.format(Locale.ROOT, "%d kB", n / 1_000)
        else -> "$n B"
    }

    fun ratio(value: Double): String = String.format(Locale.ROOT, "%.2f", value)

    /**
     * A server limit value, formatted by its key's naming convention: "_pct" keys are fractions,
     * counts stay whole, anything else is a plain number. Non-numbers are shown as text.
     */
    fun limitValue(key: String, value: JsonElement): String {
        val p = value as? JsonPrimitive ?: return value.toString()
        if (p is JsonNull) return "off"
        val number = p.doubleOrNull
        val bool = p.booleanOrNull
        return when {
            number == null && bool != null -> if (bool) "on" else "off"
            number == null -> p.content
            key.endsWith("_pct") -> plainPercent(number)
            number % 1.0 == 0.0 -> String.format(Locale.ROOT, "%,d", number.toLong())
            else -> String.format(Locale.ROOT, "%,.2f", number)
        }
    }

    /** "2026-12-19" → "Sat 19 Dec" style, localised; raw text if it isn't a date. */
    fun date(iso: String, locale: Locale = Locale.getDefault()): String = runCatching {
        java.time.LocalDate.parse(iso).format(DateTimeFormatter.ofPattern("EEE d MMM", locale))
    }.getOrDefault(iso)

    fun activityKind(kind: String): String = when (kind) {
        "signal" -> "Signal"
        "order" -> "Order"
        "blocked" -> "Blocked by risk check"
        "pause" -> "Paused"
        "resume" -> "Resumed"
        "kill" -> "Kill switch"
        "breaker" -> "Circuit breaker"
        "reconciliation" -> "Reconciliation"
        "exit" -> "Stop / target hit"
        "funding" -> "Money"
        "error" -> "Error"
        else -> kind.replace('_', ' ').replaceFirstChar { it.uppercase() }
    }

    fun quantity(value: Double): String =
        if (value % 1.0 == 0.0) value.toLong().toString() else String.format(Locale.ROOT, "%.4f", value).trimEnd('0')

    fun timestamp(iso: String?, zone: ZoneId = ZoneId.systemDefault()): String {
        if (iso.isNullOrBlank()) return "—"
        return runCatching {
            DateTimeFormatter.ofLocalizedDateTime(FormatStyle.MEDIUM, FormatStyle.SHORT)
                .withZone(zone)
                .format(Instant.parse(iso))
        }.getOrDefault(iso)
    }
}
