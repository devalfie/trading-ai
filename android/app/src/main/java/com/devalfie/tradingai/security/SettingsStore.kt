package com.devalfie.tradingai.security

import android.content.Context

/**
 * Server address plus up to three tokens. The read token is required; the control token
 * (pause/resume/kill) and the funding token (deposits/withdrawals) are optional and each is
 * encrypted under its own Keystore key, so removing one leaves the others intact.
 */
data class ServerSettings(
    val baseUrl: String,
    val token: String,
    val controlToken: String? = null,
    val fundingToken: String? = null,
)

class SettingsStore(context: Context) {
    private val prefs = context.getSharedPreferences("server", Context.MODE_PRIVATE)
    private val readCipher = KeystoreCipher("trading_ai_token_key") // v0.1 alias, kept so upgrades stay signed in
    private val controlCipher = KeystoreCipher("trading_ai_control_token_key")
    private val fundingCipher = KeystoreCipher("trading_ai_funding_token_key")

    fun load(): ServerSettings? {
        if (isDemo()) return null
        val url = prefs.getString(KEY_URL, null) ?: return null
        val token = prefs.getString(KEY_TOKEN, null)?.let(readCipher::decrypt) ?: return null
        return ServerSettings(
            baseUrl = url,
            token = token,
            controlToken = prefs.getString(KEY_CONTROL, null)?.let(controlCipher::decrypt),
            fundingToken = prefs.getString(KEY_FUNDING, null)?.let(fundingCipher::decrypt),
        )
    }

    fun isDemo(): Boolean = prefs.getBoolean(KEY_DEMO, false)
    fun isConfigured(): Boolean = isDemo() || prefs.contains(KEY_TOKEN)

    fun save(settings: ServerSettings) {
        prefs.edit()
            .putString(KEY_URL, settings.baseUrl.trim())
            .putString(KEY_TOKEN, readCipher.encrypt(settings.token.trim()))
            .putBoolean(KEY_DEMO, false)
            .apply()
        setControlToken(settings.controlToken)
        setFundingToken(settings.fundingToken)
    }

    /** Blank or null removes the control token (controls disappear from the app). */
    fun setControlToken(token: String?) = setOptional(KEY_CONTROL, controlCipher, token)

    /** Blank or null removes the funding token (deposit/withdraw disappears from the app). */
    fun setFundingToken(token: String?) = setOptional(KEY_FUNDING, fundingCipher, token)

    private fun setOptional(key: String, cipher: KeystoreCipher, token: String?) {
        val value = token?.trim().orEmpty()
        if (value.isEmpty()) {
            prefs.edit().remove(key).apply()
            cipher.deleteKey()
        } else {
            prefs.edit().putString(key, cipher.encrypt(value)).apply()
        }
    }

    fun useDemo() {
        clear()
        prefs.edit().putBoolean(KEY_DEMO, true).apply()
    }

    fun clear() {
        prefs.edit().clear().apply()
        listOf(readCipher, controlCipher, fundingCipher).forEach { it.deleteKey() }
    }

    private companion object {
        const val KEY_URL = "base_url"
        const val KEY_TOKEN = "token"
        const val KEY_CONTROL = "control_token"
        const val KEY_FUNDING = "funding_token"
        const val KEY_DEMO = "demo"
    }
}
