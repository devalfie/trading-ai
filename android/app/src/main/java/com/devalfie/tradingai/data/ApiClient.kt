package com.devalfie.tradingai.data

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.withContext
import kotlinx.serialization.DeserializationStrategy
import kotlinx.serialization.SerializationStrategy
import kotlinx.serialization.builtins.ListSerializer
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody
import okhttp3.RequestBody.Companion.toRequestBody
import java.io.IOException
import java.time.Instant
import java.util.concurrent.TimeUnit

/** An HTTP error from the server. [message] is safe to show; [code] is the server's error code, if any. */
class ApiException(
    val status: Int,
    message: String,
    val code: String? = null,
    /** From a 429's Retry-After header: how long the server wants us to wait. */
    val retryAfterSeconds: Long? = null,
) : IOException(message)

/**
 * Talks to the trading-ai mobile API over HTTPS. Three tokens, three powers:
 * the read token views data, the optional control token can pause/resume/kill,
 * the optional funding token can request and confirm transfers. Each is only
 * sent on the calls that need it.
 */
class ApiClient(
    baseUrl: String,
    private val readToken: String,
    private val controlToken: String? = null,
    fundingToken: String? = null,
    private val http: OkHttpClient = defaultClient(),
) : TradingRepository {

    // Text, not an HttpUrl: an HttpUrl prints with a trailing slash, and "$base/api" then asks
    // for "//api", which the server answers with 404.
    private val base: String = baseUrl.trim().trimEnd('/').also {
        require(it.toHttpUrl().isHttps) { "The server address must start with https://" }
    }

    override val controls: EngineControls? = controlToken?.takeIf { it.isNotBlank() }?.let { Controls(it) }
    override val funding: FundingActions? = fundingToken?.takeIf { it.isNotBlank() }?.let { Funding(it) }

    override suspend fun snapshot(equityRange: String, book: String?): Snapshot = coroutineScope {
        val warnings = java.util.Collections.synchronizedList(mutableListOf<String>())

        // A side section that fails for another reason than 404 shouldn't blank the dashboard:
        // it is left out and the reason is shown as a warning.
        suspend fun <T> part(name: String, block: suspend () -> T): T? =
            try {
                optional(block)
            } catch (e: ApiException) {
                if (e.status == 401) throw e
                warnings += "$name: ${e.message}"
                null
            } catch (e: IOException) {
                warnings += "$name: ${e.message ?: "couldn't load"}"
                null
            }

        // ?book= (v1.4) on the per-account reads; status, risk and funding stay the engine's own.
        val b = book?.let { "book=${encode(it)}" }
        fun withBook(path: String) = if (b == null) path else path + (if ('?' in path) "&" else "?") + b
        val account = async { get("account", AccountSummary.serializer()) }
        val accounts = async { part("Accounts") { accounts() } }
        val positions = async { get(withBook("positions"), ListSerializer(PositionDto.serializer())) }
        val trades = async { get(withBook("trades?limit=50"), TradesPage.serializer()) }
        val status = async { part("Status") { status() } }
        val risk = async { part("Risk") { get("risk", RiskStatus.serializer()) } }
        val equity = async { part("Equity chart") { equity(equityRange, book) } }
        val daily = async { part("Daily P&L") { get(withBook("pnl/daily?days=30"), ListSerializer(DailyPnl.serializer())) } }
        val perf = async { part("Performance") { get(withBook("performance?range=all"), Performance.serializer()) } }
        val execution = async { part("Execution") { get("execution/summary?days=30", ExecutionSummary.serializer()) } }
        val forward = async { part("Cash and fund comparison") { get("forward", ForwardDto.serializer()) } }
        val notices = async { part("Notices") { get("notices", NoticesDto.serializer()) } }
        val fundingSummary = async { part("Funding") { get("funding", FundingSummary.serializer()) } }
        val transfers = async {
            part("Transfers") { get("funding/transfers?limit=50", ListSerializer(Transfer.serializer())) }
        }
        val accountList = accounts.await()
        val dailyRows = daily.await()
        Snapshot(
            account = com.devalfie.tradingai.accounts.AccountRules.overlay(
                account.await(), accountList, book, dailyRows, java.time.LocalDate.now(java.time.ZoneOffset.UTC).toString(),
            ),
            book = book,
            accounts = accountList,
            execution = execution.await(),
            forward = forward.await(),
            notices = notices.await(),
            positions = positions.await(),
            trades = trades.await().items,
            status = status.await(),
            risk = risk.await(),
            equity = equity.await(),
            dailyPnl = dailyRows,
            performance = perf.await(),
            funding = fundingSummary.await(),
            transfers = transfers.await().orEmpty(),
            fetchedAt = Instant.now().toString(),
            warnings = warnings.toList(),
        )
    }

    override suspend fun equity(range: String, book: String?): EquityCurve? =
        optional { get("equity?range=$range&points=300" + (book?.let { "&book=${encode(it)}" } ?: ""), EquityCurve.serializer()) }

    override suspend fun accounts(): com.devalfie.tradingai.accounts.AccountsDto? =
        optional { get("accounts", com.devalfie.tradingai.accounts.AccountsDto.serializer()) }

    override suspend fun activity(afterId: Long?, limit: Int): List<ActivityEntry> {
        val query = "activity?limit=$limit" + (afterId?.let { "&after_id=$it" } ?: "")
        return get(query, ListSerializer(ActivityEntry.serializer()))
    }

    override suspend fun status(): StatusDto = get("status", StatusDto.serializer())

    override suspend fun limits(): com.devalfie.tradingai.controls.LimitsDto? =
        optional { get("controls/limits", com.devalfie.tradingai.controls.LimitsDto.serializer()) }

    // ── push registration (W2; paired devices only) ──

    @kotlinx.serialization.Serializable
    internal data class PushBody(val endpoint: String, val p256dh: String, val auth: String, @kotlinx.serialization.SerialName("min_level") val minLevel: String)

    @kotlinx.serialization.Serializable
    data class PushRegistered(
        @kotlinx.serialization.SerialName("device_id") val deviceId: String,
        @kotlinx.serialization.SerialName("min_level") val minLevel: String,
        @kotlinx.serialization.SerialName("vapid_public_key") val vapidPublicKey: String? = null,
    )

    @kotlinx.serialization.Serializable
    data class PushTest(val delivered: Boolean = false)

    /** PUT /api/v1/devices/me/push: where and how (keys) the server sends this phone's alerts. */
    suspend fun registerPush(endpoint: String, p256dh: String, auth: String, minLevel: String): PushRegistered {
        val body = json.encodeToString(PushBody.serializer(), PushBody(endpoint, p256dh, auth, minLevel)).toRequestBody(JSON_MEDIA)
        return execute(request("devices/me/push", readToken).put(body).build(), PushRegistered.serializer())
    }

    suspend fun unregisterPush() {
        withContext(Dispatchers.IO) {
            http.newCall(request("devices/me/push", readToken).delete().build()).execute().use { r ->
                if (!r.isSuccessful && r.code != 404) throw errorFor(r.code, r.body?.string(), r.header("Retry-After"))
            }
        }
    }

    suspend fun testPush(): PushTest =
        execute(request("devices/me/push/test", readToken).post("{}".toRequestBody(JSON_MEDIA)).build(), PushTest.serializer())

    override suspend fun explanation(tradeId: String?, orderId: String?): com.devalfie.tradingai.explain.Explanation? {
        val path = when {
            tradeId != null -> "trades/${encode(tradeId)}/explanation"
            orderId != null -> "orders/${encode(orderId)}/explanation"
            else -> return null
        }
        return optional { get(path, com.devalfie.tradingai.explain.Explanation.serializer()) }
    }

    override val promotion: com.devalfie.tradingai.promotion.PromotionApi = Promotion()

    /** Planned stream G routes; reads use the read token, writes the control token. */
    private inner class Promotion : com.devalfie.tradingai.promotion.PromotionApi {
        private fun writeToken(): String = controlToken?.takeIf { it.isNotBlank() }
            ?: throw ApiException(403, "This phone isn't allowed to approve strategies (needs the control permission).")

        override suspend fun strategies() =
            optional { get("strategies", com.devalfie.tradingai.promotion.StrategiesDto.serializer()) }?.strategies

        override suspend fun gates(strategyId: String) =
            optional { get("strategies/${encode(strategyId)}/gates", com.devalfie.tradingai.promotion.GatesDto.serializer()) }

        override suspend fun requestPromotion(strategyId: String) =
            post("strategies/${encode(strategyId)}/promotion/request", writeToken(), null, null as Unit?,
                com.devalfie.tradingai.promotion.PromotionRequestDto.serializer())

        override suspend fun approve(strategyId: String, request: com.devalfie.tradingai.promotion.PromotionRequestDto) =
            post(
                "strategies/${encode(strategyId)}/promotion/approve", writeToken(),
                com.devalfie.tradingai.promotion.PromotionDecisionBody.serializer(),
                com.devalfie.tradingai.promotion.PromotionDecisionBody(request.requestId, request.toStage),
                com.devalfie.tradingai.promotion.StrategyDto.serializer(),
            )

        override suspend fun reject(strategyId: String, request: com.devalfie.tradingai.promotion.PromotionRequestDto, reason: String) =
            post(
                "strategies/${encode(strategyId)}/promotion/reject", writeToken(),
                com.devalfie.tradingai.promotion.PromotionDecisionBody.serializer(),
                com.devalfie.tradingai.promotion.PromotionDecisionBody(request.requestId, request.toStage, reason),
                com.devalfie.tradingai.promotion.StrategyDto.serializer(),
            )
    }

    private inner class Controls(private val token: String) : EngineControls {
        override suspend fun pause(reason: String) =
            post("control/pause", token, PauseBody.serializer(), PauseBody(reason), StatusDto.serializer())

        override suspend fun resume() =
            post("control/resume", token, null, null, StatusDto.serializer())

        override suspend fun kill(confirm: String, reason: String) =
            post("control/kill", token, KillBody.serializer(), KillBody(confirm, reason), StatusDto.serializer())

        override suspend fun changeLimits(changes: Map<String, Double>) =
            post(
                "controls/limits", token, com.devalfie.tradingai.controls.LimitChangesBody.serializer(),
                com.devalfie.tradingai.controls.LimitChangesBody(changes), com.devalfie.tradingai.controls.LimitChangesDto.serializer(),
            )

        override suspend fun cancelPendingLimit(field: String) {
            withContext(Dispatchers.IO) {
                http.newCall(request("controls/limits/pending/${encode(field)}", token).delete().build()).execute().use { r ->
                    if (!r.isSuccessful && r.code != 404) throw errorFor(r.code, r.body?.string(), r.header("Retry-After"))
                }
            }
        }
    }

    private inner class Funding(private val token: String) : FundingActions {
        override suspend fun requestTransfer(direction: String, amount: String, bankAccountId: String, idempotencyKey: String) =
            post(
                "funding/transfers", token, TransferRequestBody.serializer(),
                TransferRequestBody(direction, amount, bankAccountId, idempotencyKey), TransferCreated.serializer(),
            )

        override suspend fun confirmTransfer(transferId: String, challenge: String, amount: String) =
            post(
                "funding/transfers/${encode(transferId)}/confirm", token, TransferConfirmBody.serializer(),
                TransferConfirmBody(challenge, amount), Transfer.serializer(),
            )

        override suspend fun cancelTransfer(transferId: String) =
            post("funding/transfers/${encode(transferId)}/cancel", token, null, null, Transfer.serializer())
    }

    /** Runs [block]; a 404 (feature not on this server) becomes null, other errors propagate. */
    private suspend fun <T> optional(block: suspend () -> T): T? =
        try {
            block()
        } catch (e: ApiException) {
            if (e.status == 404) null else throw e
        }

    /** False when the server answers but says its trading loop has stopped (/healthz 503). */
    suspend fun engineAlive(): Boolean = withContext(Dispatchers.IO) {
        http.newCall(Request.Builder().url("$base/healthz").get().build()).execute().use { it.code != 503 }
    }

    private suspend fun <T> get(path: String, strategy: DeserializationStrategy<T>): T =
        execute(request(path, readToken).get().build(), strategy)

    private suspend fun <B, T> post(
        path: String,
        token: String,
        bodySerializer: SerializationStrategy<B>?,
        body: B?,
        strategy: DeserializationStrategy<T>,
    ): T {
        val payload = if (bodySerializer != null && body != null) json.encodeToString(bodySerializer, body) else "{}"
        val requestBody: RequestBody = payload.toRequestBody(JSON_MEDIA)
        return execute(request(path, token).post(requestBody).build(), strategy)
    }

    private fun request(path: String, token: String) = Request.Builder()
        .url("$base/api/v1/$path")
        .header("Authorization", "Bearer $token")
        .header("Accept", "application/json")

    private suspend fun <T> execute(request: Request, strategy: DeserializationStrategy<T>): T =
        withContext(Dispatchers.IO) {
            http.newCall(request).execute().use { response ->
                val text = response.body?.string()
                if (!response.isSuccessful) {
                    throw errorFor(response.code, text, response.header("Retry-After"), response.header("X-Error-Code"))
                }
                json.decodeFromString(strategy, text ?: throw IOException("Empty response"))
            }
        }

    companion object {
        private val JSON_MEDIA = "application/json".toMediaType()
        internal val json = Json { ignoreUnknownKeys = true; explicitNulls = false; coerceInputValues = true }

        fun defaultClient(): OkHttpClient = OkHttpClient.Builder()
            .connectTimeout(10, TimeUnit.SECONDS)
            .readTimeout(15, TimeUnit.SECONDS)
            .build()

        private fun encode(segment: String): String = java.net.URLEncoder.encode(segment, "UTF-8")

        /**
         * Turns an error response into a message for people. Funding and control errors carry
         * {"detail": "...", "code": "..."}; FastAPI's own errors carry {"detail": "..."}.
         */
        internal fun errorFor(status: Int, body: String?, retryAfter: String? = null, errorCode: String? = null): ApiException {
            val wait = retryAfter?.trim()?.toLongOrNull()?.coerceIn(1, 3600)
            val obj = body?.let { runCatching { json.parseToJsonElement(it) as? JsonObject }.getOrNull() }
            val detail = (obj?.get("detail") as? JsonPrimitive)?.takeIf { it.isString }?.content
            // Funding puts the code in the body; v1.4 routes (promotion) send an X-Error-Code header.
            val code = (obj?.get("code") as? JsonPrimitive)?.takeIf { it.isString }?.content ?: errorCode?.trim()?.takeIf { it.isNotEmpty() }
            val fallback = when (status) {
                401 -> "The server refused the API token."
                403 -> "This token isn't allowed to do that."
                404 -> "The server has no mobile API at this address."
                409 -> "That changed on the server meanwhile. Refresh and try again."
                413 -> "That request was too large for the server."
                422 -> "The server refused that value."
                429 -> if (wait != null) "Too many attempts. Try again in ${wait}s." else "Too many attempts. Wait a minute and try again."
                503 -> "The server can't reach the broker or database right now."
                else -> "Server error $status."
            }
            val message = when {
                status == 429 -> fallback // always say how long to wait
                detail.isNullOrBlank() -> fallback
                status == 401 -> "The server refused the API token ($detail)."
                else -> detail.replaceFirstChar { it.uppercase() }
            }
            return ApiException(status, message, code, wait)
        }
    }
}
