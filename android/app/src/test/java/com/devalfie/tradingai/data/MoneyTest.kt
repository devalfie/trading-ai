package com.devalfie.tradingai.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.math.BigDecimal

class MoneyTest {
    private fun wire(input: String, max: BigDecimal? = null): String =
        (Money.parse(input, max) as Money.Parsed.Ok).wire

    @Test fun acceptsWhatPeopleType() {
        assertEquals("250.00", wire("250"))
        assertEquals("250.50", wire("250.5"))
        assertEquals("1250.00", wire("1,250.00"))
        assertEquals("40.00", wire(" $40 "))
        assertEquals("0.01", wire("0.01"))
    }

    @Test fun rejectsBadAmounts() {
        listOf("", "  ", "abc", "-5", "0", "0.00", "1.234", "1e3", "12.", ".5").forEach {
            assertTrue("'$it' should be invalid", Money.parse(it) is Money.Parsed.Invalid)
        }
    }

    @Test fun enforcesMaximum() {
        val max = BigDecimal("100.00")
        assertEquals("100.00", wire("100", max))
        assertTrue(Money.parse("100.01", max) is Money.Parsed.Invalid)
    }

    @Test fun sameAmountComparesMoneyNotText() {
        assertTrue(Money.sameAmount("250.00", "250"))
        assertTrue(Money.sameAmount("1250.00", "1,250"))
        assertFalse(Money.sameAmount("250.00", "205"))
        assertFalse(Money.sameAmount("250.00", ""))
    }

    @Test fun serverFloatsRoundDownToCents() {
        assertEquals(BigDecimal("2500.00"), Money.fromServer(2500.0))
        assertEquals(BigDecimal("0.29"), Money.fromServer(0.29))
        assertEquals(BigDecimal("10.99"), Money.fromServer(10.999))
    }
}
