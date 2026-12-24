package com.devalfie.tradingai.data

import java.time.Instant

/** Small pure functions behind the screens, kept here so they can be unit tested. */
object Insights {

    /** Merges newly polled activity (newest first) into the feed, dropping duplicates, capped at [cap]. */
    fun mergeActivity(existing: List<ActivityEntry>, incoming: List<ActivityEntry>, cap: Int = 200): List<ActivityEntry> {
        if (incoming.isEmpty()) return existing
        return (incoming + existing).distinctBy { it.id }.sortedByDescending { it.id }.take(cap)
    }

    fun newestActivityId(feed: List<ActivityEntry>): Long? = feed.maxOfOrNull { it.id }

    /** One headline for the engine's state, worst first, or null when everything is normal. */
    data class Banner(val text: String, val critical: Boolean)

    fun banner(status: StatusDto?, risk: RiskStatus?): Banner? {
        val breaker = risk?.circuitBreaker
        return when {
            // Worst first: nothing the user presses lifts the floor.
            status?.floorBlocked == true -> Banner(
                "Loss floor reached: the account is too far below its high. New trades stay blocked, and Resume does not lift this.",
                true,
            )
            breaker?.tripped == true ->
                Banner("Circuit breaker tripped: ${breaker.reason ?: "loss limit reached"}. Trading is halted until you resume.", true)
            status?.riskHalted == true -> Banner("Trading halted by risk limits. Resume to continue.", true)
            status?.paused == true -> Banner("Paused: ${status.pauseReason ?: "no new orders"}. Open positions are untouched.", false)
            status?.reconciliationOk == false -> Banner(
                "Broker and app records disagree: " + status.reconciliationIssues.take(2).joinToString("; ").ifBlank { "check the server" },
                true,
            )
            else -> null
        }
    }

    /**
     * Maps an equity curve into chart coordinates (0..width, 0..height, y down), with a little
     * headroom so the line doesn't touch the edges. Returns an empty list for fewer than 2 points.
     */
    fun chartPoints(values: List<Double>, width: Float, height: Float, padFraction: Float = 0.08f): List<Pair<Float, Float>> {
        if (values.size < 2 || width <= 0f || height <= 0f) return emptyList()
        val min = values.min()
        val max = values.max()
        val span = (max - min).takeIf { it > 0.0 } ?: 1.0 // flat line → draw in the middle
        val pad = height * padFraction
        val usable = height - 2 * pad
        val stepX = width / (values.size - 1)
        return values.mapIndexed { i, v ->
            val y = if (max == min) height / 2 else pad + usable * (1f - ((v - min) / span).toFloat())
            i * stepX to y
        }
    }

    /** Change over the curve: absolute and as a fraction of the first point. */
    fun curveChange(points: List<EquityPoint>): Pair<Double, Double>? {
        if (points.size < 2) return null
        val first = points.first().equity
        val last = points.last().equity
        return (last - first) to (if (first != 0.0) (last - first) / first else 0.0)
    }

    /** "max_position_pct" → "Max position %". Server limit keys shown as readable labels. */
    fun limitLabel(key: String): String {
        val words = key.split('_').filter { it.isNotBlank() }.map {
            when (it) {
                "pct" -> "%"
                "usd" -> "USD"
                else -> it
            }
        }
        return words.joinToString(" ").replaceFirstChar { it.uppercase() }
    }

    /**
     * The server's transfer limits as sentences a person can use. Its bookkeeping ones
     * (how many may wait, how long a confirmation lasts) are left out.
     */
    fun fundingLimits(limits: Map<String, kotlinx.serialization.json.JsonElement>, currency: String): List<Pair<String, String>> {
        fun number(key: String) = (limits[key] as? kotlinx.serialization.json.JsonPrimitive)?.content?.toDoubleOrNull()
        return listOfNotNull(
            number("max_deposit")?.let { "Largest deposit" to Format.money(it, currency) },
            number("max_withdrawal")?.let { "Largest withdrawal" to Format.money(it, currency) },
            number("max_daily_withdrawal")?.let { "Most you can withdraw in a day" to Format.money(it, currency) },
            number("cooling_off_hours")?.let { "Wait before using a new bank account" to "${it.toInt()} hours" },
        )
    }

    /** A bank account can receive withdrawals once its cooling-off time has passed. */
    fun withdrawalsAllowed(account: BankAccount, now: Instant = Instant.now()): Boolean {
        val from = account.withdrawalsAllowedFrom ?: return true
        return runCatching { !Instant.parse(from).isAfter(now) }.getOrDefault(false)
    }

    val TERMINAL_TRANSFER = setOf("settled", "failed", "cancelled", "expired")

    fun transferStatusLabel(status: String): String = when (status) {
        "awaiting_confirmation" -> "Waiting for your confirmation"
        "submitted" -> "Submitted"
        "settled" -> "Settled"
        "failed" -> "Failed"
        "cancelled" -> "Cancelled"
        "expired" -> "Expired"
        else -> status.replace('_', ' ').replaceFirstChar { it.uppercase() }
    }

    /** How a transfer was settled, in words, or null when it isn't settled. */
    fun settlementLabel(t: Transfer): String? = when (t.settledBy) {
        "auto" -> "Matched automatically to broker activity" + (t.matchedActivityId?.let { " $it" } ?: "")
        "manual" -> "Marked settled by the server operator"
        null -> null
        else -> "Settled (${t.settledBy})"
    }

    /** Only https links from the server are opened, so a bad config can't launch other schemes. */
    fun safeManualUrl(url: String?): String? = url?.trim()?.takeIf { it.startsWith("https://", ignoreCase = true) }
}
