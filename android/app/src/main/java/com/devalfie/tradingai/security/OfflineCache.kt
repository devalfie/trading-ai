package com.devalfie.tradingai.security

import android.content.Context
import com.devalfie.tradingai.data.ApiClient
import com.devalfie.tradingai.data.Snapshot
import java.io.File

/**
 * Last good snapshot, so the app can show something when the server is unreachable.
 * Encrypted with its own Keystore key and stored in app-private storage (excluded from
 * backups), so a copied file reveals nothing. Cleared on disconnect.
 */
class OfflineCache(context: Context) {
    private val file = File(context.noBackupFilesDir, "snapshot.enc")
    private val cipher = KeystoreCipher("trading_ai_cache_key")

    fun save(snapshot: Snapshot) {
        runCatching {
            val text = ApiClient.json.encodeToString(Snapshot.serializer(), snapshot)
            val tmp = File(file.parentFile, file.name + ".tmp")
            tmp.writeText(cipher.encrypt(text))
            tmp.renameTo(file)
        }
    }

    fun load(): Snapshot? = runCatching {
        if (!file.exists()) return null
        val text = cipher.decrypt(file.readText()) ?: return null
        ApiClient.json.decodeFromString(Snapshot.serializer(), text)
    }.getOrNull()

    fun clear() {
        file.delete()
        cipher.deleteKey()
    }
}
