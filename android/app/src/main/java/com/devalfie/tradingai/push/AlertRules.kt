package com.devalfie.tradingai.push

import com.devalfie.tradingai.data.ActivityEntry
import com.devalfie.tradingai.data.Format
import com.devalfie.tradingai.data.Insights
import com.devalfie.tradingai.data.Snapshot
import java.time.DayOfWeek
import java.time.Instant
import java.time.LocalTime
import java.time.ZoneId
import java.time.ZoneOffset

/** Notification channels. Critical can bypass Do Not Disturb only if the user allows it in system settings. */
enum class AlertChannel(val id: String, val title: String, val description: String) {
    Critical("critical", "Critical", "Kill switch, circuit breaker, records that don't match, errors"),
    Trades("trades", "Trades", "Orders filled, stops and targets hit, orders blocked"),
    Money("money", "Money", "Deposits and withdrawals"),
    Info("info", "Other", "Pauses, resumes and other engine news"),
}

/**
 * What to show for one activity entry. [publicText] is the lock-screen version: it never
 * contains amounts, symbols or reasons (VISIBILITY_PRIVATE shows it while the phone is locked).
 */
data class PlannedAlert(
    val channel: AlertChannel,
    val title: String,
    val text: String,
    val publicText: String,
    val activityId: Long,
)

/** Which activity becomes a notification. Pure, so it is unit tested without a device. */
object AlertRules {
    /** Signals are noisy (one per cycle per symbol); everything else the user may want to know. */
    private val SILENT_KINDS = setOf("signal")

    fun plan(entry: ActivityEntry, minLevel: String = "info"): PlannedAlert? {
        if (entry.kind in SILENT_KINDS && entry.level == "info") return null
        if (rank(entry.level) < rank(minLevel)) return null
        val channel = when {
            entry.level == "critical" || entry.kind in setOf("kill", "breaker", "reconciliation", "error") -> AlertChannel.Critical
            entry.kind in setOf("order", "exit", "blocked") -> AlertChannel.Trades
            entry.kind == "funding" -> AlertChannel.Money
            else -> AlertChannel.Info
        }
        val title = when (entry.kind) {
            "kill" -> "Kill switch fired"
            "breaker" -> "Circuit breaker tripped"
            "reconciliation" -> "Broker records don't match"
            "error" -> "Engine error"
            "order" -> "Order" + (entry.symbol?.let { " · $it" } ?: "")
            "exit" -> "Stop or target hit" + (entry.symbol?.let { " · $it" } ?: "")
            "blocked" -> "Order blocked by a risk check"
            "funding" -> "Money"
            "pause" -> "Trading paused"
            "resume" -> "Trading resumed"
            else -> "Trading AI"
        }
        val public = when (channel) {
            AlertChannel.Critical -> "Needs your attention. Unlock to see details."
            AlertChannel.Trades -> "Trading activity. Unlock to see details."
            AlertChannel.Money -> "Money update. Unlock to see details."
            AlertChannel.Info -> "Engine update."
        }
        return PlannedAlert(channel, title, entry.message, public, entry.id)
    }

    /**
     * New entries to notify about, oldest first, at most [max] (a summary covers the rest).
     * With no [lastSeenId] (first run) nothing is shown: old history isn't news.
     */
    fun newAlerts(feed: List<ActivityEntry>, lastSeenId: Long?, minLevel: String = "info", max: Int = 5): List<PlannedAlert> {
        if (lastSeenId == null) return emptyList()
        return feed.filter { it.id > lastSeenId }.sortedBy { it.id }.mapNotNull { plan(it, minLevel) }.takeLast(max)
    }

    /**
     * A decrypted web push from the server: {"title","message","level","kind","activity_id"?}.
     * Uses the same channels and redacted lock-screen text as the polled alerts.
     */
    fun planPush(json: String): PlannedAlert? {
        val obj = runCatching { kotlinx.serialization.json.Json.parseToJsonElement(json) as? kotlinx.serialization.json.JsonObject }
            .getOrNull() ?: return null
        fun str(k: String) = (obj[k] as? kotlinx.serialization.json.JsonPrimitive)?.takeIf { it.isString }?.content
        val message = str("message") ?: return null
        val id = (obj["activity_id"] as? kotlinx.serialization.json.JsonPrimitive)?.content?.toLongOrNull()
            ?: (message.hashCode().toLong() and 0x7fffffff)
        val entry = ActivityEntry(id, "", str("kind") ?: "info", str("level") ?: "info", message)
        val planned = plan(entry) ?: return null
        return planned.copy(title = str("title") ?: planned.title)
    }

    /** How long the engine has been unreachable, and whether the user has been told. */
    data class Outage(val since: Long? = null, val alerted: Boolean = false)

    const val OUTAGE_ALERT_ID = -1L
    private const val OUTAGE_AFTER_MS = 30 * 60 * 1000L

    /**
     * A dead computer can't send its own alert, so the phone raises one after half an hour of
     * failed checks. Returns the new state and the alert to post now, if any.
     */
    fun outage(previous: Outage, ok: Boolean, now: Long): Pair<Outage, PlannedAlert?> {
        if (ok) return Outage() to null
        val since = previous.since ?: now
        if (previous.alerted || now - since < OUTAGE_AFTER_MS) return Outage(since, previous.alerted) to null
        val alert = PlannedAlert(
            AlertChannel.Critical,
            "Engine not answering",
            "No healthy answer for 30 minutes. Check that the computer is on and awake, and that Tailscale is connected on both devices.",
            "Needs your attention. Unlock to see details.",
            OUTAGE_ALERT_ID,
        )
        return Outage(since, true) to alert
    }

    const val SUMMARY_ALERT_ID = OUTAGE_ALERT_ID - 1

    /**
     * Once after each US trading day: what you have, what it did today, and whether anything
     * needs you. Returns the day it is for and the alert, or null when none is due.
     *
     * Only between the close and midnight UTC, while "today" on the server still means that day.
     */
    fun dailySummary(
        snapshot: Snapshot,
        lastDay: String?,
        now: Instant,
        engineAnswers: Boolean = true,
    ): Pair<String, PlannedAlert>? {
        val newYork = now.atZone(ZoneId.of("America/New_York"))
        val day = newYork.toLocalDate()
        if (day.dayOfWeek == DayOfWeek.SATURDAY || day.dayOfWeek == DayOfWeek.SUNDAY) return null
        if (newYork.toLocalTime() < LocalTime.of(16, 15) || day != now.atZone(ZoneOffset.UTC).toLocalDate()) return null
        if (day.toString() == lastDay) return null

        val account = snapshot.account
        // Figures the server stamped on an earlier day must never be called today's.
        val stamped = runCatching { Instant.parse(account.asOf).atZone(ZoneOffset.UTC).toLocalDate() }.getOrNull()
        if (stamped != day) return null
        val c = account.currency
        val pounds = account.gbp?.let { " (about ${Format.money(it.equity, "GBP")})" } ?: ""
        val needs = buildList {
            if (!engineAnswers) add("the engine is not answering its health check")
            Insights.banner(snapshot.status, snapshot.risk)?.let { add(it.text) }
            snapshot.notices?.notices?.forEach { add(it.title) }
        }
        val closing = when {
            needs.isNotEmpty() -> "Needs a look: ${needs.joinToString("; ")}"
            snapshot.notices != null && snapshot.status != null && snapshot.warnings.isEmpty() -> "Nothing needs you."
            else -> "Open the app to check on the engine." // not everything loaded: don't reassure
        }
        val practice = if (account.mode == "live") "" else " (practice money)"
        return day.toString() to PlannedAlert(
            AlertChannel.Info,
            "Today: ${Format.signedMoney(account.dailyPnl, c)}$practice",
            "You have ${Format.money(account.equity, c)}$pounds. $closing",
            "Your daily summary. Unlock to see it.",
            SUMMARY_ALERT_ID,
        )
    }

    fun rank(level: String): Int = when (level) {
        "critical" -> 2
        "warning" -> 1
        else -> 0
    }
}
