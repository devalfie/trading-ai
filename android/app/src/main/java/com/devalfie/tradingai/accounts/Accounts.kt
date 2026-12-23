package com.devalfie.tradingai.accounts

import com.devalfie.tradingai.data.AccountSummary
import com.devalfie.tradingai.data.DailyPnl
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

/**
 * Multi-account view, contract v1.4 (docs/mobile-api.md "Multi-account view"). A *book* is
 * one account's history on the server (`alpaca:<id>`, `paper:<name>`). Read endpoints take
 * `?book=`; `all` means every listed book together. 404 = no database: the switcher hides.
 */
@Serializable
data class AccountsDto(
    @SerialName("default_book") val defaultBook: String? = null,
    val books: List<BookDto> = emptyList(),
    val consolidated: List<ConsolidatedDto> = emptyList(),
    @SerialName("as_of") val asOf: String? = null,
)

@Serializable
data class BookDto(
    val book: String,
    val label: String = book,
    val broker: String = "",
    val mode: String = "unknown",      // paper | live | unknown
    val currency: String = "USD",
    val equity: Double? = null,
    val cash: Double? = null,
    @SerialName("buying_power") val buyingPower: Double? = null,
    @SerialName("unrealised_pnl") val unrealisedPnl: Double? = null,
    @SerialName("open_positions") val openPositions: Int = 0,
    @SerialName("updated_at") val updatedAt: String? = null,
    val running: Boolean = false,
    val stale: Boolean = false,
    @SerialName("is_default") val isDefault: Boolean = false,
)

@Serializable
data class ConsolidatedDto(
    val currency: String,
    val equity: Double,
    val cash: Double,
    @SerialName("unrealised_pnl") val unrealisedPnl: Double = 0.0,
    @SerialName("open_positions") val openPositions: Int = 0,
    val books: List<String> = emptyList(),
    @SerialName("stale_books") val staleBooks: List<String> = emptyList(),
    @SerialName("updated_at") val updatedAt: String? = null,
)

const val ALL_BOOKS = "all"

object AccountRules {
    /** Show the switcher only when there is something to switch between. */
    fun showSwitcher(a: AccountsDto?): Boolean = a != null && a.books.size > 1

    /** "All accounts" only makes sense in one currency (the server never sums across them). */
    fun canShowAll(a: AccountsDto): Boolean = a.consolidated.size == 1 && a.books.size > 1

    fun label(a: AccountsDto?, book: String?): String = when {
        a == null || book == null -> a?.books?.firstOrNull { it.isDefault || it.book == a.defaultBook }?.label ?: "This engine"
        book == ALL_BOOKS -> "All accounts"
        else -> a.books.firstOrNull { it.book == book }?.label ?: book
    }

    fun modeTag(b: BookDto): String = when (b.mode) {
        "live" -> "LIVE"
        "paper" -> "paper"
        else -> ""
    }

    /**
     * `/account` always describes the engine's own account. For another book (or all), the
     * headline figures come from `/accounts` instead. P&L today is the last daily-P&L row
     * when it is today's; drawdown isn't known per book here, so it is left at zero.
     */
    fun overlay(base: AccountSummary, accounts: AccountsDto?, book: String?, daily: List<DailyPnl>?, today: String): AccountSummary {
        if (book == null || accounts == null) return base
        val todayPnl = daily?.lastOrNull()?.takeIf { it.date == today }?.pnl ?: 0.0
        if (book == ALL_BOOKS) {
            val c = accounts.consolidated.singleOrNull() ?: return base
            return base.copy(
                accountId = "All accounts", currency = c.currency, cash = c.cash, equity = c.equity,
                buyingPower = c.cash, unrealisedPnl = c.unrealisedPnl, dailyPnl = todayPnl, weeklyPnl = null,
                totalPnl = 0.0, currentDrawdown = 0.0, maxDrawdown = null,
                mode = if (accounts.books.any { it.mode == "live" }) "live" else "paper",
                gbp = null, // those pounds are the engine's own account
                asOf = c.updatedAt ?: accounts.asOf ?: base.asOf,
            )
        }
        val b = accounts.books.firstOrNull { it.book == book } ?: return base
        if (b.isDefault) return base
        return base.copy(
            accountId = b.label, currency = b.currency, cash = b.cash ?: 0.0, equity = b.equity ?: 0.0,
            buyingPower = b.buyingPower ?: b.cash ?: 0.0, unrealisedPnl = b.unrealisedPnl, dailyPnl = todayPnl,
            weeklyPnl = null, totalPnl = 0.0, currentDrawdown = 0.0, maxDrawdown = null,
            mode = if (b.mode == "live") "live" else "paper", asOf = b.updatedAt ?: base.asOf,
            gbp = null,
        )
    }
}
