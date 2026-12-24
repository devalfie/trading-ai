package com.devalfie.tradingai.data

import kotlinx.serialization.json.Json
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class NoticesTest {
    private val json = Json { ignoreUnknownKeys = true }

    @Test fun readsTheServersAnswer() {
        val body = """{"notices":[{"key":"backup_prices","level":"warning","title":"Price source trouble: SPY","detail":"d"}],
            "real_money":{"locked":true,"reasons":["Not yet."]},"as_of":"2026-12-24T03:00:00Z"}"""
        val dto = json.decodeFromString(NoticesDto.serializer(), body)
        assertEquals("Price source trouble: SPY", dto.notices.single().title)
        assertEquals(listOf("Not yet."), dto.realMoney?.reasons)
    }

    @Test fun transferLimitsReadAsMoneyAndHideBookkeeping() {
        val limits = mapOf(
            "max_daily_withdrawal" to kotlinx.serialization.json.JsonPrimitive(2500.0),
            "cooling_off_hours" to kotlinx.serialization.json.JsonPrimitive(48.0),
            "challenge_ttl_seconds" to kotlinx.serialization.json.JsonPrimitive(300),
        )
        assertEquals(
            listOf("Most you can withdraw in a day" to "$2,500.00", "Wait before using a new bank account" to "48 hours"),
            Insights.fundingLimits(limits, "USD"),
        )
    }

    @Test fun realMoneyMayBeAbsent() {
        assertNull(json.decodeFromString(NoticesDto.serializer(), """{"notices":[],"real_money":null}""").realMoney)
    }
}
