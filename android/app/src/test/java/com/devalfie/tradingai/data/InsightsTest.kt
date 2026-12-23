package com.devalfie.tradingai.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.time.Instant

class InsightsTest {
    private fun act(id: Long) = ActivityEntry(id, "2026-12-20T09:00:00Z", "order", "info", "entry $id")

    @Test
    fun lossFloorOutranksEveryOtherBanner() {
        val status = StatusDto(paused = true, riskHalted = true, floorBlocked = true)
        val banner = Insights.banner(status, null)!!
        assertTrue(banner.critical)
        assertTrue(banner.text.startsWith("Loss floor reached"))
    }

    @Test fun mergeActivityDedupesSortsAndCaps() {
        val existing = listOf(act(3), act(2), act(1))
        val merged = Insights.mergeActivity(existing, listOf(act(5), act(4), act(3)))
        assertEquals(listOf(5L, 4L, 3L, 2L, 1L), merged.map { it.id })
        assertEquals(listOf(5L, 4L), Insights.mergeActivity(existing, listOf(act(5), act(4)), cap = 2).map { it.id })
        assertEquals(existing, Insights.mergeActivity(existing, emptyList()))
        assertEquals(5L, Insights.newestActivityId(merged))
        assertNull(Insights.newestActivityId(emptyList()))
    }

    @Test fun bannerShowsWorstStateFirst() {
        val paused = StatusDto(paused = true, pauseReason = "manual")
        val tripped = RiskStatus(circuitBreaker = CircuitBreaker(tripped = true, reason = "daily loss 3.1%"))
        assertTrue(Insights.banner(paused, tripped)!!.text.startsWith("Circuit breaker tripped: daily loss 3.1%"))
        assertFalse(Insights.banner(paused, null)!!.critical)
        assertTrue(Insights.banner(StatusDto(reconciliationOk = false, reconciliationIssues = listOf("AAPL qty")), null)!!.critical)
        assertNull(Insights.banner(StatusDto(), RiskStatus()))
        assertNull(Insights.banner(null, null))
    }

    @Test fun chartPointsFitTheBox() {
        val pts = Insights.chartPoints(listOf(100.0, 110.0, 105.0), 200f, 100f, padFraction = 0f)
        assertEquals(listOf(0f to 100f, 100f to 0f, 200f to 50f), pts)
        assertTrue(Insights.chartPoints(listOf(1.0), 100f, 100f).isEmpty())
        // flat line sits in the middle instead of dividing by zero
        assertEquals(listOf(0f to 50f, 100f to 50f), Insights.chartPoints(listOf(5.0, 5.0), 100f, 100f))
    }

    @Test fun curveChange() {
        val pts = listOf(EquityPoint("a", 100_000.0), EquityPoint("b", 101_000.0))
        assertEquals(1_000.0 to 0.01, Insights.curveChange(pts))
        assertNull(Insights.curveChange(pts.take(1)))
    }

    @Test fun limitLabels() {
        assertEquals("Max daily loss %", Insights.limitLabel("max_daily_loss_pct"))
        assertEquals("Max orders per minute", Insights.limitLabel("max_orders_per_minute"))
    }

    @Test fun withdrawalCoolingOff() {
        val now = Instant.parse("2026-12-20T10:00:00Z")
        assertTrue(Insights.withdrawalsAllowed(BankAccount("a", "A", "1234", "2026-12-19T10:00:00Z"), now))
        assertFalse(Insights.withdrawalsAllowed(BankAccount("a", "A", "1234", "2026-12-22T10:00:00Z"), now))
        assertTrue(Insights.withdrawalsAllowed(BankAccount("a", "A", "1234", null), now))
        assertFalse(Insights.withdrawalsAllowed(BankAccount("a", "A", "1234", "garbage"), now))
    }

    @Test fun settlementLabels() {
        val t = Transfer("tr_1", "deposit", 100.0, "USD", "ba_1", "settled", "2026-12-20T10:00:00Z")
        assertNull(Insights.settlementLabel(t))
        assertEquals("Matched automatically to broker activity act_9", Insights.settlementLabel(t.copy(settledBy = "auto", matchedActivityId = "act_9")))
        assertEquals("Marked settled by the server operator", Insights.settlementLabel(t.copy(settledBy = "manual")))
        assertTrue(t.copy(provider = "external", bankAccountId = "external").external)
        assertFalse(t.external)
    }

    @Test fun onlyHttpsManualLinksAreOpened() {
        assertEquals("https://app.alpaca.markets", Insights.safeManualUrl(" https://app.alpaca.markets "))
        assertNull(Insights.safeManualUrl("http://example.com"))
        assertNull(Insights.safeManualUrl("intent://evil"))
        assertNull(Insights.safeManualUrl(null))
    }
}
