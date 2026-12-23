package com.devalfie.tradingai.data

import com.devalfie.tradingai.accounts.AccountRules
import com.devalfie.tradingai.accounts.AccountsDto
import com.devalfie.tradingai.accounts.BookDto
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class PoundsTest {
    private fun parse(gbp: String) = ApiClient.json.decodeFromString(
        AccountSummary.serializer(),
        """{"account_id":"a","cash":10.0,"equity":20.0,"buying_power":10.0,"as_of":"2026-12-23T00:00:00Z","gbp":$gbp}""",
    )

    @Test
    fun `pounds are read when sent and absent when null`() {
        val gbp = parse("""{"rate":1.25,"rate_date":"2026-12-22","equity":16.0,"cash":8.0,"total_pnl":-1.0}""").gbp!!
        assertEquals(Pounds(1.25, "2026-12-22", 16.0, 8.0, -1.0), gbp)
        assertNull(parse("null").gbp)
    }

    @Test
    fun `another account does not borrow the engine's pounds`() {
        val base = parse("""{"rate":1.25,"rate_date":"2026-12-22","equity":16.0,"cash":8.0,"total_pnl":0.0}""")
        val accounts = AccountsDto(books = listOf(BookDto(book = "other", label = "Other", equity = 5.0)), defaultBook = "own")
        assertNull(AccountRules.overlay(base, accounts, "other", null, "2026-12-23").gbp)
    }
}
