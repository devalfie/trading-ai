package com.devalfie.tradingai.widget

import com.devalfie.tradingai.data.Format
import com.devalfie.tradingai.data.Insights
import com.devalfie.tradingai.data.Snapshot
import java.time.Duration
import java.time.Instant

enum class EngineState(val label: String, val spoken: String) {
    Running("Running", "engine running"),
    Paused("Paused", "engine paused"),
    Halted("Halted", "trading halted"),
    Unknown("No data", "no data yet"),
}

/** Everything the widget and tile draw. Built from the offline cache only: no network, no tokens. */
data class WidgetContent(
    val pnl: String,
    val pnlPct: String,
    val up: Boolean?,
    val equity: String,
    val state: EngineState,
    val updated: String,
    val stale: Boolean,
    val hidden: Boolean,
    val spark: List<Double>,
    val description: String,
)

object WidgetModel {
    const val MASK = "•••"
    const val DEFAULT_PRIVACY_HOURS = 12L
    private val STALE_AFTER = Duration.ofHours(1)

    fun state(snapshot: Snapshot?): EngineState {
        val status = snapshot?.status ?: return if (snapshot == null) EngineState.Unknown else EngineState.Running
        return when {
            snapshot.risk?.circuitBreaker?.tripped == true || status.riskHalted -> EngineState.Halted
            status.paused -> EngineState.Paused
            else -> EngineState.Running
        }
    }

    /**
     * Privacy rules: amounts are hidden while the phone is locked, and (privacy mode, on by
     * default) unless the app was unlocked in the last [privacyHours].
     */
    fun amountsVisible(deviceLocked: Boolean, privacyMode: Boolean, lastUnlock: Instant?, now: Instant, privacyHours: Long): Boolean {
        if (deviceLocked) return false
        if (!privacyMode) return true
        return lastUnlock != null && !lastUnlock.isAfter(now) && Duration.between(lastUnlock, now).toHours() < privacyHours
    }

    fun build(
        snapshot: Snapshot?,
        now: Instant,
        deviceLocked: Boolean,
        lastUnlock: Instant?,
        privacyMode: Boolean = true,
        privacyHours: Long = DEFAULT_PRIVACY_HOURS,
    ): WidgetContent {
        val state = state(snapshot)
        val account = snapshot?.account
        val visible = amountsVisible(deviceLocked, privacyMode, lastUnlock, now, privacyHours)
        val fetched = (snapshot?.fetchedAt ?: account?.asOf)?.let { runCatching { Instant.parse(it) }.getOrNull() }
        val stale = fetched == null || Duration.between(fetched, now) > STALE_AFTER
        val updated = fetched?.let { ago(Duration.between(it, now)) } ?: "never"
        if (account == null) {
            return WidgetContent(MASK, "", null, MASK, state, updated, true, !visible, emptyList(), "Trading AI, ${state.spoken}")
        }
        val dayPct = if (account.equity - account.dailyPnl != 0.0) account.dailyPnl / (account.equity - account.dailyPnl) else 0.0
        val up = account.dailyPnl >= 0
        val pnl = if (visible) Format.signedMoney(account.dailyPnl, account.currency) else MASK
        val pct = Format.percent(dayPct)
        val spokenPct = String.format(java.util.Locale.ROOT, "%.1f", kotlin.math.abs(dayPct * 100))
        // The percentage isn't an amount, so it stays speakable/visible even in privacy mode.
        val description = "Today ${if (up) "up" else "down"} $spokenPct percent, ${state.spoken}, updated $updated"
        return WidgetContent(
            pnl = pnl,
            pnlPct = pct,
            up = up,
            equity = if (visible) Format.money(account.equity, account.currency) else MASK,
            state = state,
            updated = updated,
            stale = stale,
            hidden = !visible,
            // The line's shape reveals amounts over time, so it is hidden with them.
            spark = if (visible) snapshot.equity?.points?.map { it.equity }.orEmpty() else emptyList(),
            description = description,
        )
    }

    fun ago(d: Duration): String = when {
        d.isNegative || d.toMinutes() < 1 -> "just now"
        d.toMinutes() < 60 -> "${d.toMinutes()} min ago"
        d.toHours() < 24 -> "${d.toHours()} h ago"
        else -> "${d.toDays()} d ago"
    }

    /** For the sparkline: the same scaling as the in-app chart. */
    fun sparkPoints(values: List<Double>, w: Float, h: Float) = Insights.chartPoints(values, w, h)
}
