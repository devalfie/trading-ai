package com.devalfie.tradingai.data

/** Read-only source of account data, used with the read token. */
interface TradingRepository {
    /** Account, positions and trades are required; the optional parts come back null on 404. */
    suspend fun snapshot(equityRange: String = "1m", book: String? = null): Snapshot

    suspend fun equity(range: String, book: String? = null): EquityCurve?

    /** Every account (book) on the server, or null when it has no database (404). */
    suspend fun accounts(): com.devalfie.tradingai.accounts.AccountsDto? = null

    /** Newest first. With [afterId], only entries newer than that id. */
    suspend fun activity(afterId: Long? = null, limit: Int = 50): List<ActivityEntry>

    suspend fun status(): StatusDto

    /**
     * Why a trade or order happened. Give [tradeId] for a closed trade, or [orderId] (an
     * activity entry's explanation_id) for an order. Null when none was saved (404).
     */
    suspend fun explanation(tradeId: String? = null, orderId: String? = null): com.devalfie.tradingai.explain.Explanation?

    /** Adjustable hard limits, or null when the server doesn't offer them (404). */
    suspend fun limits(): com.devalfie.tradingai.controls.LimitsDto? = null

    /** Strategy stages and step-up approvals (reads with the read token, writes need control). */
    val promotion: com.devalfie.tradingai.promotion.PromotionApi? get() = null

    /** Engine controls, or null when no control token is stored on this phone. */
    val controls: EngineControls?

    /** Deposits and withdrawals, or null when no funding token is stored on this phone. */
    val funding: FundingActions?
}

/** Needs the control token. Every call returns the engine status after the action. */
interface EngineControls {
    suspend fun pause(reason: String): StatusDto
    suspend fun resume(): StatusDto

    /** Pauses and closes every position. [confirm] must be exactly "KILL". */
    suspend fun kill(confirm: String, reason: String): StatusDto

    /** Tightening applies at once; loosening is scheduled by the server. */
    suspend fun changeLimits(changes: Map<String, Double>): com.devalfie.tradingai.controls.LimitChangesDto

    suspend fun cancelPendingLimit(field: String)
}

/** Needs the funding token. Amounts are decimal strings, never floats. */
interface FundingActions {
    suspend fun requestTransfer(direction: String, amount: String, bankAccountId: String, idempotencyKey: String): TransferCreated
    suspend fun confirmTransfer(transferId: String, challenge: String, amount: String): Transfer
    suspend fun cancelTransfer(transferId: String): Transfer
}
