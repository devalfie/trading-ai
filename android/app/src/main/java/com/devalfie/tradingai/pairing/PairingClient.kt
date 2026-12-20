package com.devalfie.tradingai.pairing

import com.devalfie.tradingai.data.ApiClient
import com.devalfie.tradingai.security.ServerSettings
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.serialization.Serializable
import kotlinx.serialization.builtins.ListSerializer
import okhttp3.CertificatePinner
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import java.util.concurrent.TimeUnit

@Serializable
data class PairResponse(
    val device_id: String,
    val name: String,
    val scopes: List<String>,
    val token: String,
)

@Serializable
data class DeviceInfo(
    val device_id: String,
    val name: String,
    val scopes: List<String>,
    val created_at: String,
    val last_seen_at: String? = null,
    val current: Boolean = false,
)

/**
 * The result of pairing. One device token carries all of this phone's powers; the server
 * checks its scopes on every call. [toServerSettings] fits it into the existing three-slot
 * settings, so ApiClient works unchanged: the same token fills each slot its scopes allow.
 */
data class PairedDevice(val baseUrl: String, val deviceId: String, val name: String, val scopes: Set<String>, val token: String, val pins: List<String>) {
    fun toServerSettings(): ServerSettings = ServerSettings(
        baseUrl = baseUrl,
        token = token,
        controlToken = token.takeIf { "control" in scopes },
        fundingToken = token.takeIf { "funding" in scopes },
    )
}

/** Pins only apply to Tailscale hosts; any other address (your own proxy) isn't pinned. */
fun pinnerFor(baseUrl: String, pins: List<String>): CertificatePinner? {
    val host = baseUrl.toHttpUrl().host
    if (pins.size < PairingLink.MIN_PINS || !host.endsWith(".ts.net")) return null
    return CertificatePinner.Builder().apply { pins.forEach { add(host, "sha256/$it") } }.build()
}

fun pinnedClient(baseUrl: String, pins: List<String>): OkHttpClient = OkHttpClient.Builder()
    .connectTimeout(10, TimeUnit.SECONDS)
    .readTimeout(15, TimeUnit.SECONDS)
    .apply { pinnerFor(baseUrl, pins)?.let(::certificatePinner) }
    .build()

/** POST /api/v1/pair, GET /api/v1/devices and DELETE /api/v1/devices/{id}. */
class PairingClient(private val clientFor: (PairingLink) -> OkHttpClient = { pinnedClient(it.baseUrl, it.pins) }) {

    /** Swaps the one-time code for this phone's token. The code is dead afterwards, win or lose. */
    suspend fun pair(link: PairingLink): PairedDevice = withContext(Dispatchers.IO) {
        val body = ApiClient.json.encodeToString(PairBody.serializer(), PairBody(link.code))
            .toRequestBody("application/json".toMediaType())
        val request = Request.Builder().url("${link.baseUrl}/api/v1/pair").post(body).build()
        clientFor(link).newCall(request).execute().use { response ->
            val text = response.body?.string()
            if (!response.isSuccessful) throw ApiClient.errorFor(response.code, text, response.header("Retry-After"))
            val out = ApiClient.json.decodeFromString(PairResponse.serializer(), text.orEmpty())
            PairedDevice(link.baseUrl, out.device_id, out.name, out.scopes.toSet(), out.token, link.pins)
        }
    }

    suspend fun devices(baseUrl: String, token: String, pins: List<String> = emptyList()): List<DeviceInfo> = withContext(Dispatchers.IO) {
        val request = Request.Builder().url("$baseUrl/api/v1/devices").header("Authorization", "Bearer $token").get().build()
        clientFor(PairingLink(baseUrl, "", pins)).newCall(request).execute().use { response ->
            val text = response.body?.string()
            if (!response.isSuccessful) throw ApiClient.errorFor(response.code, text, response.header("Retry-After"))
            ApiClient.json.decodeFromString(ListSerializer(DeviceInfo.serializer()), text.orEmpty())
        }
    }

    /** "Remove this phone": the server forgets the token, so a lost phone's copy is useless. */
    suspend fun revoke(baseUrl: String, token: String, deviceId: String, pins: List<String> = emptyList()) = withContext(Dispatchers.IO) {
        val request = Request.Builder().url("$baseUrl/api/v1/devices/$deviceId").header("Authorization", "Bearer $token").delete().build()
        clientFor(PairingLink(baseUrl, "", pins)).newCall(request).execute().use { response ->
            // 401 means it is already gone: same outcome for the user.
            if (!response.isSuccessful && response.code != 401) {
                throw ApiClient.errorFor(response.code, response.body?.string(), response.header("Retry-After"))
            }
        }
    }

    @Serializable
    private data class PairBody(val code: String)
}
