package com.devalfie.tradingai.data

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

/*
 * Wire format of the read-only mobile API, as described in docs/mobile-api.md.
 * Field names follow the Python domain models in src/trading_ai/core/models.py
 * (AccountInfo, Position, Trade, PortfolioSnapshot), so the server side can
 * serialise them almost directly.
 */

@Serializable
data class AccountSummary(
    @SerialName("account_id") val accountId: String,
    val currency: String = "USD",
    val cash: Double,
    val equity: Double,
    @SerialName("buying_power") val buyingPower: Double,
    @SerialName("total_pnl") val totalPnl: Double = 0.0,
    @SerialName("daily_pnl") val dailyPnl: Double = 0.0,
    @SerialName("current_drawdown") val currentDrawdown: Double = 0.0,
    val mode: String = "paper", // "paper" or "live"
    @SerialName("as_of") val asOf: String,
)

@Serializable
data class PositionDto(
    val symbol: String,
    val side: String, // "buy" (long) or "sell" (short)
    val quantity: Double,
    @SerialName("avg_entry_price") val avgEntryPrice: Double,
    @SerialName("last_price") val lastPrice: Double? = null,
    @SerialName("market_value") val marketValue: Double,
    @SerialName("unrealised_pnl") val unrealisedPnl: Double,
    @SerialName("stop_loss") val stopLoss: Double? = null,
    @SerialName("take_profit") val takeProfit: Double? = null,
    @SerialName("opened_at") val openedAt: String? = null,
)

@Serializable
data class TradeDto(
    @SerialName("trade_id") val tradeId: String,
    val symbol: String,
    val side: String,
    val quantity: Double,
    @SerialName("entry_price") val entryPrice: Double,
    @SerialName("exit_price") val exitPrice: Double,
    @SerialName("entry_time") val entryTime: String,
    @SerialName("exit_time") val exitTime: String,
    @SerialName("net_pnl") val netPnl: Double,
    @SerialName("pnl_pct") val pnlPct: Double,
    val strategy: String? = null,
)

@Serializable
data class TradesPage(
    val items: List<TradeDto>,
    @SerialName("next_cursor") val nextCursor: String? = null,
)

/** Everything the dashboard shows, fetched together so the screens agree with each other. */
data class Snapshot(
    val account: AccountSummary,
    val positions: List<PositionDto>,
    val trades: List<TradeDto>,
)
