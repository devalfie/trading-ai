package com.devalfie.tradingai.data

import java.math.BigDecimal
import java.math.RoundingMode

/**
 * Amounts the user types for deposits and withdrawals. Kept as BigDecimal and sent as a
 * decimal string ("250.00") so no float rounding ever touches money, matching the server.
 */
object Money {
    sealed interface Parsed {
        data class Ok(val amount: BigDecimal) : Parsed {
            /** Wire form: always two decimals, no grouping, e.g. "1250.00". */
            val wire: String get() = amount.setScale(2, RoundingMode.UNNECESSARY).toPlainString()
        }
        data class Invalid(val reason: String) : Parsed
    }

    /**
     * Accepts what people type: "250", "250.5", "1,250.00", " $40 ". Rejects negatives, zero,
     * more than two decimals and amounts over [max] (when given).
     */
    fun parse(input: String, max: BigDecimal? = null): Parsed {
        val cleaned = input.trim().removePrefix("$").removePrefix("£").removePrefix("€").trim().replace(",", "")
        if (cleaned.isEmpty()) return Parsed.Invalid("Enter an amount.")
        if (!AMOUNT.matches(cleaned)) return Parsed.Invalid("Use numbers only, with up to two decimal places.")
        val value = cleaned.toBigDecimal()
        return when {
            value.signum() <= 0 -> Parsed.Invalid("The amount must be more than zero.")
            max != null && value > max -> Parsed.Invalid("The most you can use here is ${max.setScale(2, RoundingMode.DOWN).toPlainString()}.")
            else -> Parsed.Ok(value)
        }
    }

    /** True when the re-typed amount is the same money as the first one ("250" == "250.00"). */
    fun sameAmount(first: String, again: String): Boolean {
        val a = parse(first) as? Parsed.Ok ?: return false
        val b = parse(again) as? Parsed.Ok ?: return false
        return a.amount.compareTo(b.amount) == 0
    }

    /** A server float (e.g. available_to_withdraw) as an exact cents value for limits. */
    fun fromServer(value: Double): BigDecimal = BigDecimal.valueOf(value).setScale(2, RoundingMode.DOWN)

    private val AMOUNT = Regex("""\d{1,9}(\.\d{1,2})?""")
}
