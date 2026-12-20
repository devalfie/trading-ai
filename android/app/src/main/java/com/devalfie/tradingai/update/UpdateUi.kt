package com.devalfie.tradingai.update

import android.content.Context

/** What the update dialog shows. Null in UiState = dialog closed. */
sealed interface UpdateUi {
    data object Checking : UpdateUi
    data object UpToDate : UpdateUi
    data class Available(val manifest: UpdateManifest) : UpdateUi
    data class Blocked(val reason: String) : UpdateUi
    /** Android must allow this app to install apps first (one-time system setting). */
    data class NeedsPermission(val manifest: UpdateManifest) : UpdateUi
    data class Downloading(val manifest: UpdateManifest, val progress: Float) : UpdateUi
    /** The system installer has taken over (it shows its own confirmation). */
    data object Installing : UpdateUi
    data class Failed(val message: String) : UpdateUi
}

/** Update-check settings (not secret). */
class UpdatePrefs(context: Context) {
    private val prefs = context.getSharedPreferences("updates", Context.MODE_PRIVATE)

    /** Check GitHub Releases once a day when the app is opened. On by default. */
    var autoCheck: Boolean
        get() = prefs.getBoolean("auto_check", true)
        set(v) = prefs.edit().putBoolean("auto_check", v).apply()

    var lastCheckMillis: Long
        get() = prefs.getLong("last_check", 0)
        set(v) = prefs.edit().putLong("last_check", v).apply()

    fun dueForCheck(now: Long): Boolean = autoCheck && now - lastCheckMillis >= DAY_MS

    private companion object {
        const val DAY_MS = 24L * 60 * 60 * 1000
    }
}
