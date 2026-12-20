package com.devalfie.tradingai.data

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.withContext
import kotlinx.serialization.DeserializationStrategy
import kotlinx.serialization.builtins.ListSerializer
import kotlinx.serialization.json.Json
import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.OkHttpClient
import okhttp3.Request
import java.io.IOException
import java.util.concurrent.TimeUnit

class ApiException(val code: Int, message: String) : IOException(message)

/**
 * Talks to the trading-ai mobile API over HTTPS with a bearer token.
 * Only GET requests exist here: the app cannot place orders or move money.
 */
class ApiClient(
    baseUrl: String,
    private val token: String,
    private val http: OkHttpClient = defaultClient(),
) : TradingRepository {

    private val base: HttpUrl = baseUrl.trimEnd('/').toHttpUrl().also {
        require(it.isHttps) { "The server address must start with https://" }
    }

    private val json = Json { ignoreUnknownKeys = true }

    override suspend fun snapshot(): Snapshot = coroutineScope {
        val account = async { get("account", AccountSummary.serializer()) }
        val positions = async { get("positions", ListSerializer(PositionDto.serializer())) }
        val trades = async { get("trades?limit=50", TradesPage.serializer()) }
        Snapshot(account.await(), positions.await(), trades.await().items)
    }

    private suspend fun <T> get(path: String, strategy: DeserializationStrategy<T>): T =
        withContext(Dispatchers.IO) {
            val request = Request.Builder()
                .url("$base/api/v1/$path")
                .header("Authorization", "Bearer $token")
                .header("Accept", "application/json")
                .get()
                .build()
            http.newCall(request).execute().use { response ->
                if (!response.isSuccessful) {
                    val reason = when (response.code) {
                        401, 403 -> "The server refused the API token."
                        404 -> "The server has no mobile API at this address."
                        else -> "Server error ${response.code}."
                    }
                    throw ApiException(response.code, reason)
                }
                val body = response.body?.string() ?: throw IOException("Empty response")
                json.decodeFromString(strategy, body)
            }
        }

    companion object {
        fun defaultClient(): OkHttpClient = OkHttpClient.Builder()
            .connectTimeout(10, TimeUnit.SECONDS)
            .readTimeout(15, TimeUnit.SECONDS)
            .build()
    }
}
