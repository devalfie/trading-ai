package com.devalfie.tradingai.push

import com.devalfie.tradingai.data.ActivityEntry
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class AlertRulesTest {
    private fun e(id: Long, kind: String, level: String = "info", msg: String = "Filled BUY 50 AAPL @ 228.10", symbol: String? = "AAPL") =
        ActivityEntry(id, "2026-12-20T10:00:00Z", kind, level, msg, symbol)

    @Test fun channels() {
        assertEquals(AlertChannel.Critical, AlertRules.plan(e(1, "kill", "critical"))!!.channel)
        assertEquals(AlertChannel.Critical, AlertRules.plan(e(1, "breaker", "warning"))!!.channel)
        assertEquals(AlertChannel.Trades, AlertRules.plan(e(1, "order"))!!.channel)
        assertEquals(AlertChannel.Trades, AlertRules.plan(e(1, "exit"))!!.channel)
        assertEquals(AlertChannel.Money, AlertRules.plan(e(1, "funding"))!!.channel)
        assertEquals(AlertChannel.Info, AlertRules.plan(e(1, "pause"))!!.channel)
    }

    @Test fun routineSignalsAreSilent() {
        assertNull(AlertRules.plan(e(1, "signal")))
        assertTrue(AlertRules.plan(e(1, "signal", "warning")) != null)
    }

    @Test fun minimumLevel() {
        assertNull(AlertRules.plan(e(1, "order"), minLevel = "warning"))
        assertTrue(AlertRules.plan(e(1, "kill", "critical"), minLevel = "critical") != null)
    }

    @Test fun lockScreenTextHasNoDetails() {
        AlertChannel.entries.forEach { _ -> }
        listOf(e(1, "order"), e(2, "funding", msg = "Withdrawal of 250.00 settled"), e(3, "kill", "critical", "KILL: closing AAPL")).forEach {
            val p = AlertRules.plan(it)!!
            assertFalse(p.publicText.contains("AAPL"))
            assertFalse(p.publicText.any { c -> c.isDigit() })
        }
    }

    @Test fun firstRunShowsNothingThenOnlyNewOnes() {
        val feed = listOf(e(5, "order"), e(4, "exit"), e(3, "order"))
        assertTrue(AlertRules.newAlerts(feed, lastSeenId = null).isEmpty())
        assertEquals(listOf(4L, 5L), AlertRules.newAlerts(feed, lastSeenId = 3).map { it.activityId })
        assertEquals(listOf(5L), AlertRules.newAlerts(feed, lastSeenId = 3, max = 1).map { it.activityId })
    }
}
