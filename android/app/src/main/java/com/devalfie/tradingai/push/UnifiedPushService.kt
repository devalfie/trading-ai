package com.devalfie.tradingai.push

import com.devalfie.tradingai.data.ApiClient
import com.devalfie.tradingai.pairing.PairingStore
import com.devalfie.tradingai.pairing.pinnedClient
import com.devalfie.tradingai.security.SettingsStore
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import org.unifiedpush.android.connector.FailedReason
import org.unifiedpush.android.connector.PushService
import org.unifiedpush.android.connector.data.PushEndpoint
import org.unifiedpush.android.connector.data.PushMessage

/**
 * Real-time alerts through UnifiedPush (the ntfy app as distributor; no Firebase). The
 * distributor gives us an endpoint and WebPush keys; we hand them to the server
 * (PUT /api/v1/devices/me/push). The server encrypts each alert to those keys (RFC 8291),
 * and the connector decrypts it here before [onMessage].
 */
class UnifiedPushService : PushService() {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    override fun onNewEndpoint(endpoint: PushEndpoint, instance: String) {
        val keys = endpoint.pubKeySet ?: return // without keys the server couldn't encrypt: refuse plaintext
        val prefs = AlertPrefs(this)
        val api = PushApi.client(this) ?: return
        scope.launch {
            runCatching { api.registerPush(endpoint.url, keys.pubKey, keys.auth, prefs.minLevel) }
                .onSuccess { prefs.pushEndpoint = endpoint.url }
                .onFailure { prefs.pushEndpoint = null }
        }
    }

    override fun onMessage(message: PushMessage, instance: String) {
        if (!message.decrypted) return // only accept what was encrypted to this phone's keys
        Alerts.createChannels(this)
        AlertRules.planPush(message.content.decodeToString())?.let { Alerts.post(this, it) }
    }

    override fun onRegistrationFailed(reason: FailedReason, instance: String) {
        AlertPrefs(this).pushEndpoint = null
    }

    override fun onUnregistered(instance: String) {
        AlertPrefs(this).pushEndpoint = null
        val api = PushApi.client(this) ?: return
        scope.launch { runCatching { api.unregisterPush() } }
    }
}

object PushApi {
    /** Only paired phones can receive push (the server keys endpoints by device). */
    fun client(context: android.content.Context): ApiClient? {
        val pairing = PairingStore(context)
        if (pairing.deviceId == null) return null
        val settings = SettingsStore(context).load() ?: return null
        return ApiClient(settings.baseUrl, settings.token, http = pinnedClient(settings.baseUrl, pairing.pins))
    }
}
