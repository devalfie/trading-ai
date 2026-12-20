package com.devalfie.tradingai.widget

import android.content.Context
import java.time.Instant

/** When the app was last unlocked (for privacy mode) and whether privacy mode is on. Not secret. */
class WidgetPrefs(context: Context) {
    private val prefs = context.getSharedPreferences("widget", Context.MODE_PRIVATE)

    fun markUnlocked(now: Instant = Instant.now()) = prefs.edit().putLong("last_unlock", now.toEpochMilli()).apply()

    val lastUnlock: Instant? get() = prefs.getLong("last_unlock", 0).takeIf { it > 0 }?.let(Instant::ofEpochMilli)

    var privacyMode: Boolean
        get() = prefs.getBoolean("privacy", true)
        set(v) = prefs.edit().putBoolean("privacy", v).apply()

    fun clear() = prefs.edit().clear().apply()
}
