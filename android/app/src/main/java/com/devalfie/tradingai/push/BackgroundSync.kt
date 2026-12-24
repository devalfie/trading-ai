package com.devalfie.tradingai.push

import android.content.Context
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.NetworkType
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import com.devalfie.tradingai.data.ApiClient
import com.devalfie.tradingai.data.ApiException
import com.devalfie.tradingai.data.Insights
import com.devalfie.tradingai.pairing.PairingStore
import com.devalfie.tradingai.pairing.pinnedClient
import com.devalfie.tradingai.security.OfflineCache
import com.devalfie.tradingai.security.SettingsStore
import com.devalfie.tradingai.widget.WidgetUpdater
import java.util.concurrent.TimeUnit

/**
 * Every 15 minutes (Android's minimum): fetch new activity (after_id) and raise alerts, refresh
 * the encrypted offline cache, then redraw the widget from that cache. This is the zero-setup
 * path: no Firebase, no push server. Real-time push via UnifiedPush comes on top of it.
 */
class BackgroundSync(context: Context, params: WorkerParameters) : CoroutineWorker(context, params) {

    override suspend fun doWork(): Result {
        val ctx = applicationContext
        Alerts.createChannels(ctx)
        val store = SettingsStore(ctx)
        val prefs = AlertPrefs(ctx)
        if (store.isDemo()) {
            WidgetUpdater.updateAll(ctx)
            return Result.success()
        }
        val settings = store.load() ?: return Result.success()
        val pairing = PairingStore(ctx)
        val http = if (pairing.deviceId != null) pinnedClient(settings.baseUrl, pairing.pins) else ApiClient.defaultClient()
        val api = ApiClient(settings.baseUrl, settings.token, http = http)
        return try {
            if (prefs.enabled) {
                val feed = api.activity(afterId = prefs.lastSeenId, limit = 50)
                // With instant push working, the server already sent these: only move the marker on.
                if (prefs.pushEndpoint == null) {
                    AlertRules.newAlerts(feed, prefs.lastSeenId, prefs.minLevel).forEach { Alerts.post(ctx, it) }
                }
                (Insights.newestActivityId(feed) ?: prefs.lastSeenId ?: newestId(api))?.let { prefs.lastSeenId = it }
            }
            val snapshot = api.snapshot("1d")
            OfflineCache(ctx).save(snapshot)
            if (prefs.enabled && Alerts.permitted(ctx)) {
                AlertRules.dailySummary(snapshot, prefs.lastSummaryDay, java.time.Instant.now(), api.engineAlive())?.let { (day, alert) ->
                    Alerts.post(ctx, alert)
                    prefs.lastSummaryDay = day
                }
            }
            WidgetUpdater.updateAll(ctx)
            checkOutage(ctx, prefs, ok = api.engineAlive())
            Result.success()
        } catch (e: ApiException) {
            if (e.status >= 500) checkOutage(ctx, prefs, ok = false)
            if (e.status == 401) Result.success() else afterFailure(prefs) // a revoked token: stay quiet
        } catch (e: java.io.IOException) {
            WidgetUpdater.updateAll(ctx) // shows the cached data as stale
            checkOutage(ctx, prefs, ok = false)
            afterFailure(prefs)
        }
    }

    /**
     * With alerts on, keep the 15-minute schedule: a retry backs off for up to 5 hours, which
     * would leave the outage alert up, and new alerts late, long after the engine is back.
     */
    private fun afterFailure(prefs: AlertPrefs): Result = if (prefs.enabled) Result.success() else Result.retry()

    private fun checkOutage(ctx: Context, prefs: AlertPrefs, ok: Boolean) {
        if (!prefs.enabled) {
            prefs.outage = AlertRules.Outage() // an old start time would alert at once when re-enabled
            return
        }
        val (next, alert) = AlertRules.outage(prefs.outage, ok, System.currentTimeMillis())
        if (ok && prefs.outage.alerted) Alerts.cancel(ctx, AlertRules.OUTAGE_ALERT_ID)
        alert?.let { Alerts.post(ctx, it) }
        prefs.outage = next
    }

    private suspend fun newestId(api: ApiClient): Long? = Insights.newestActivityId(api.activity(limit = 1))

    companion object {
        private const val NAME = "background-sync"

        fun schedule(context: Context) {
            val request = PeriodicWorkRequestBuilder<BackgroundSync>(15, TimeUnit.MINUTES)
                .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build())
                .build()
            WorkManager.getInstance(context).enqueueUniquePeriodicWork(NAME, ExistingPeriodicWorkPolicy.KEEP, request)
        }

        fun cancel(context: Context) = WorkManager.getInstance(context).cancelUniqueWork(NAME)
    }
}

/** Alert settings and the last activity id already notified (not secret). */
class AlertPrefs(context: Context) {
    private val prefs = context.getSharedPreferences("alerts", Context.MODE_PRIVATE)

    var enabled: Boolean
        get() = prefs.getBoolean("enabled", false)
        set(v) = prefs.edit().putBoolean("enabled", v).apply()

    /** "info" (everything except routine signals), "warning" or "critical". */
    var minLevel: String
        get() = prefs.getString("min_level", "info") ?: "info"
        set(v) = prefs.edit().putString("min_level", v).apply()

    /** Set while the server holds this phone's UnifiedPush endpoint (instant alerts on). */
    var pushEndpoint: String?
        get() = prefs.getString("push_endpoint", null)
        set(v) = prefs.edit().apply { if (v == null) remove("push_endpoint") else putString("push_endpoint", v) }.apply()

    var lastSeenId: Long?
        get() = prefs.getLong("last_seen_id", -1).takeIf { it >= 0 }
        set(v) = prefs.edit().apply { if (v == null) remove("last_seen_id") else putLong("last_seen_id", v) }.apply()

    /** The US trading day the last daily summary was for. */
    var lastSummaryDay: String?
        get() = prefs.getString("summary_day", null)
        set(v) = prefs.edit().putString("summary_day", v).apply()

    var outage: AlertRules.Outage
        get() = AlertRules.Outage(
            prefs.getLong("down_since", -1).takeIf { it >= 0 },
            prefs.getBoolean("down_alerted", false),
        )
        set(v) = prefs.edit().putLong("down_since", v.since ?: -1).putBoolean("down_alerted", v.alerted).apply()

    fun clear() = prefs.edit().clear().apply()
}
