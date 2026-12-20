package com.devalfie.tradingai.security

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

data class ServerSettings(val baseUrl: String, val token: String)

/**
 * Stores the server address and API token. The token is encrypted with an
 * AES key that lives in the Android Keystore (hardware-backed on most phones)
 * and never leaves it. Backups of these prefs are excluded in the manifest.
 */
class SettingsStore(context: Context) {
    private val prefs = context.getSharedPreferences("server", Context.MODE_PRIVATE)

    fun load(): ServerSettings? {
        if (prefs.getBoolean(KEY_DEMO, false)) return null
        val url = prefs.getString(KEY_URL, null) ?: return null
        val blob = prefs.getString(KEY_TOKEN, null) ?: return null
        val token = runCatching { decrypt(blob) }.getOrNull() ?: return null
        return ServerSettings(url, token)
    }

    fun isDemo(): Boolean = prefs.getBoolean(KEY_DEMO, false)
    fun isConfigured(): Boolean = isDemo() || prefs.contains(KEY_TOKEN)

    fun save(settings: ServerSettings) {
        prefs.edit()
            .putString(KEY_URL, settings.baseUrl.trim())
            .putString(KEY_TOKEN, encrypt(settings.token.trim()))
            .putBoolean(KEY_DEMO, false)
            .apply()
    }

    fun useDemo() {
        prefs.edit().clear().putBoolean(KEY_DEMO, true).apply()
    }

    fun clear() {
        prefs.edit().clear().apply()
        runCatching { keyStore().deleteEntry(KEY_ALIAS) }
    }

    private fun keyStore(): KeyStore = KeyStore.getInstance(ANDROID_KEYSTORE).apply { load(null) }

    private fun key(): SecretKey {
        (keyStore().getEntry(KEY_ALIAS, null) as? KeyStore.SecretKeyEntry)?.let { return it.secretKey }
        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, ANDROID_KEYSTORE)
        generator.init(
            KeyGenParameterSpec.Builder(KEY_ALIAS, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256)
                .build()
        )
        return generator.generateKey()
    }

    private fun encrypt(plain: String): String {
        val cipher = Cipher.getInstance(TRANSFORMATION).apply { init(Cipher.ENCRYPT_MODE, key()) }
        val out = cipher.iv + cipher.doFinal(plain.toByteArray(Charsets.UTF_8))
        return Base64.encodeToString(out, Base64.NO_WRAP)
    }

    private fun decrypt(blob: String): String {
        val bytes = Base64.decode(blob, Base64.NO_WRAP)
        val iv = bytes.copyOfRange(0, IV_BYTES)
        val cipher = Cipher.getInstance(TRANSFORMATION).apply {
            init(Cipher.DECRYPT_MODE, key(), GCMParameterSpec(128, iv))
        }
        return String(cipher.doFinal(bytes, IV_BYTES, bytes.size - IV_BYTES), Charsets.UTF_8)
    }

    private companion object {
        const val ANDROID_KEYSTORE = "AndroidKeyStore"
        const val KEY_ALIAS = "trading_ai_token_key"
        const val TRANSFORMATION = "AES/GCM/NoPadding"
        const val IV_BYTES = 12
        const val KEY_URL = "base_url"
        const val KEY_TOKEN = "token"
        const val KEY_DEMO = "demo"
    }
}
