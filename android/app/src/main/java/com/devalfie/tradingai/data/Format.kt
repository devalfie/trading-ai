package com.devalfie.tradingai.data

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
