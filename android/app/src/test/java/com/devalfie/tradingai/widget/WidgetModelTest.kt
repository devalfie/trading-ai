package com.devalfie.tradingai.widget

import com.devalfie.tradingai.data.CircuitBreaker
import com.devalfie.tradingai.data.DemoRepository
import com.devalfie.tradingai.data.RiskStatus
import com.devalfie.tradingai.data.StatusDto
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.time.Duration
import java.time.Instant

class WidgetModelTest {
    private val now = Instant.parse("2026-12-20T12:00:00Z")
    private val snap = runBlocking { DemoRepository { now }.snapshot("1d") }

    @Test fun amountsHiddenWhileLocked() {
        val c = WidgetModel.build(snap, now, deviceLocked = true, lastUnlock = now, privacyMode = false)
        assertTrue(c.hidden)
        assertEquals(WidgetModel.MASK, c.pnl)
        assertEquals(WidgetModel.MASK, c.equity)
        assertTrue("sparkline shape is hidden too", c.spark.isEmpty())
    }

    @Test fun privacyModeNeedsRecentUnlock() {
        assertTrue(WidgetModel.build(snap, now, false, lastUnlock = null).hidden)
        assertTrue(WidgetModel.build(snap, now, false, lastUnlock = now.minus(Duration.ofHours(13))).hidden)
        val visible = WidgetModel.build(snap, now, false, lastUnlock = now.minus(Duration.ofHours(1)))
        assertFalse(visible.hidden)
        assertEquals("-$312.60", visible.pnl)
        assertTrue(visible.spark.size >= 2)
        assertFalse(WidgetModel.build(snap, now, false, lastUnlock = null, privacyMode = false).hidden)
    }

    @Test fun spokenDescription() {
        val c = WidgetModel.build(snap, now, deviceLocked = true, lastUnlock = null)
        assertEquals("Today down 0.3 percent, engine running, updated just now", c.description)
        assertFalse("no amounts in the spoken text", c.description.contains("$"))
    }

    @Test fun engineState() {
        assertEquals(EngineState.Unknown, WidgetModel.state(null))
        assertEquals(EngineState.Paused, WidgetModel.state(snap.copy(status = StatusDto(paused = true))))
        assertEquals(EngineState.Halted, WidgetModel.state(snap.copy(risk = RiskStatus(circuitBreaker = CircuitBreaker(tripped = true)))))
        assertEquals(EngineState.Running, WidgetModel.state(snap))
        val empty = WidgetModel.build(null, now, false, now)
        assertEquals("never", empty.updated)
        assertTrue(empty.stale)
    }

    @Test fun staleAfterAnHour() {
        assertFalse(WidgetModel.build(snap, now.plus(Duration.ofMinutes(30)), false, now).stale)
        val old = WidgetModel.build(snap, now.plus(Duration.ofHours(3)), false, now)
        assertTrue(old.stale)
        assertEquals("3 h ago", old.updated)
    }

    /** Acceptance rule: widget code never touches the network or tokens. */
    @Test fun widgetCodeHasNoNetworkAccess() {
        val dir = listOf("src/main/java/com/devalfie/tradingai/widget", "app/src/main/java/com/devalfie/tradingai/widget")
            .map(::File).first { it.isDirectory }
        val forbidden = listOf("ApiClient", "okhttp", "pinnedClient", "SettingsStore().load", ".load()?.token", "HttpURLConnection", "java.net.URL")
        dir.listFiles()!!.filter { it.extension == "kt" }.forEach { f ->
            val text = f.readText()
            forbidden.forEach { bad -> assertFalse("${f.name} uses $bad", text.contains(bad)) }
        }
    }
}
