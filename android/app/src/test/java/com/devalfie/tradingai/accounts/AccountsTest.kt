package com.devalfie.tradingai.accounts

import com.devalfie.tradingai.data.AccountSummary
import com.devalfie.tradingai.data.ApiClient
import com.devalfie.tradingai.data.DailyPnl
import com.devalfie.tradingai.data.ExecutionSummary
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test

class AccountsTest {
    // Verbatim output of trading_ai.api.accounts.AccountsOut and execution TcaSummaryOut (v1.4).
    private val serverAccounts = """{"default_book":"alpaca:PA1","books":[{"book":"alpaca:PA1","label":"Alpaca paper","broker":"alpaca","mode":"paper","currency":"USD","equity":100000.0,"cash":60000.0,"buying_power":120000.0,"unrealised_pnl":12.5,"open_positions":3,"updated_at":"2026-12-21T09:00:00+00:00","running":true,"stale":false,"is_default":true},{"book":"alpaca:LV1","label":"Alpaca live","broker":"alpaca","mode":"live","currency":"USD","equity":5000.0,"cash":4000.0,"buying_power":4000.0,"unrealised_pnl":-3.0,"open_positions":1,"updated_at":"2026-12-21T09:00:00+00:00","running":false,"stale":true,"is_default":false}],"consolidated":[{"currency":"USD","equity":105000.0,"cash":64000.0,"unrealised_pnl":9.5,"open_positions":4,"books":["alpaca:PA1","alpaca:LV1"],"stale_books":["alpaca:LV1"],"updated_at":"2026-12-21T09:00:00+00:00"}],"as_of":"2026-12-21T09:00:00+00:00"}"""
    private val serverExecution = """{"fills":10,"orders":4,"notional":50000.0,"avg_slippage_bps":2.5,"avg_slice_slippage_bps":1.0,"avg_spread_bps":3.0,"limit_fill_share":0.6,"cost_usd":12.5,"commission":1.0,"days":30,"by_symbol":{"SPY":{"fills":10,"orders":4,"notional":50000.0,"avg_slippage_bps":2.5,"avg_slice_slippage_bps":1.0,"avg_spread_bps":3.0,"limit_fill_share":0.6,"cost_usd":12.5,"commission":1.0}}}"""

    private val accounts = ApiClient.json.decodeFromString(AccountsDto.serializer(), serverAccounts)
    private val base = AccountSummary("PA1", "USD", 60_000.0, 100_000.0, 120_000.0, totalPnl = 500.0, dailyPnl = 40.0,
        currentDrawdown = 0.02, maxDrawdown = 0.05, mode = "paper", asOf = "2026-12-21T09:00:00Z")
    private val daily = listOf(DailyPnl("2026-12-21", 5_010.0, 5_000.0, 0.0, -10.0, -0.002))

    @Test fun `decodes the real server responses`() {
        assertEquals("alpaca:PA1", accounts.defaultBook)
        assertEquals(2, accounts.books.size)
        assertTrue(accounts.books[1].stale)
        assertEquals(listOf("alpaca:LV1"), accounts.consolidated.single().staleBooks)
        val ex = ApiClient.json.decodeFromString(ExecutionSummary.serializer(), serverExecution)
        assertEquals(10, ex.fills)
        assertEquals(0.6, ex.limitFillShare!!, 0.0)
    }

    @Test fun `switcher rules`() {
        assertTrue(AccountRules.showSwitcher(accounts))
        assertFalse(AccountRules.showSwitcher(accounts.copy(books = accounts.books.take(1))))
        assertFalse(AccountRules.showSwitcher(null))
        assertTrue(AccountRules.canShowAll(accounts))
        assertFalse(AccountRules.canShowAll(accounts.copy(consolidated = accounts.consolidated + accounts.consolidated[0].copy(currency = "GBP"))))
        assertEquals("Alpaca paper", AccountRules.label(accounts, null))
        assertEquals("Alpaca live", AccountRules.label(accounts, "alpaca:LV1"))
        assertEquals("All accounts", AccountRules.label(accounts, ALL_BOOKS))
        assertEquals("LIVE", AccountRules.modeTag(accounts.books[1]))
    }

    @Test fun `own book keeps the engine's account as is`() {
        assertSame(base, AccountRules.overlay(base, accounts, null, daily, "2026-12-21"))
        assertSame(base, AccountRules.overlay(base, accounts, "alpaca:PA1", daily, "2026-12-21"))
        assertSame(base, AccountRules.overlay(base, null, "alpaca:LV1", daily, "2026-12-21"))
    }

    @Test fun `another book takes its figures from accounts and today's pnl row`() {
        val a = AccountRules.overlay(base, accounts, "alpaca:LV1", daily, "2026-12-21")
        assertEquals(5_000.0, a.equity, 0.0)
        assertEquals(4_000.0, a.cash, 0.0)
        assertEquals("live", a.mode)
        assertEquals(-10.0, a.dailyPnl, 0.0)
        assertEquals(0.0, a.currentDrawdown, 0.0) // not known per book: never show the engine's
        assertEquals(0.0, AccountRules.overlay(base, accounts, "alpaca:LV1", daily, "2026-12-22").dailyPnl, 0.0)
    }

    @Test fun `all accounts uses the single-currency total`() {
        val a = AccountRules.overlay(base, accounts, ALL_BOOKS, daily, "2026-12-21")
        assertEquals(105_000.0, a.equity, 0.0)
        assertEquals("live", a.mode) // any live book makes the total "live"
        assertEquals("All accounts", a.accountId)
    }
}
