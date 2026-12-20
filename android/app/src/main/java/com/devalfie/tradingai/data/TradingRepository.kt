package com.devalfie.tradingai.data

/** Read-only source of account data. There are deliberately no write methods. */
interface TradingRepository {
    suspend fun snapshot(): Snapshot
}
