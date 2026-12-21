package com.devalfie.tradingai.promotion

import com.devalfie.tradingai.data.ApiClient
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class PromotionTest {
    @Test fun `decodes leniently, including unknown stages and extra fields`() {
        val text = """{"strategies":[{"id":"tsmom","name":"Trend","stage":"paper","next_stage":"live-small",
            "gates_passed":6,"gates_total":6,"extra":true,
            "request":{"request_id":"r1","from_stage":"paper","to_stage":"live-small","status":"pending"}},
            {"id":"x","stage":"incubator"}]}"""
        val dto = ApiClient.json.decodeFromString(StrategiesDto.serializer(), text)
        assertEquals("live-small", dto.strategies[0].request!!.toStage)
        assertEquals("x", dto.strategies[1].name)
        assertEquals("Incubator", stageLabel(dto.strategies[1].stage))
    }

    // Verbatim output of trading_ai.governance.router models (StrategiesOut, GatesOut), v1.4.
    private val serverStrategies = """{"strategies":[{"id":"tsmom","name":"Trend","kind":"tsmom","stage":"paper","stage_label":"Paper","entered_at":"2026-12-21T09:00:00Z","next_stage":"live-small","capital_cap":null,"gates_passed":6,"gates_total":6,"configured":true,"request":{"request_id":"req1","strategy_id":"tsmom","from_stage":"paper","to_stage":"live-small","status":"pending","requested_at":"2026-12-21T09:00:00Z","requested_by":"device:ab (Pixel)","expires_at":"2026-12-21T09:00:00Z","decided_at":null,"decided_by":null,"reason":null}}]}"""
    private val serverGates = """{"strategy_id":"tsmom","stage":"paper","next_stage":"live-small","gates":[{"name":"psr","label":"PSR","value":null,"required":0.95,"comparison":"gte","unit":"ratio","passed":false,"note":"not enough trades"}],"ready":false}"""

    @Test fun `decodes the real v1_4 server responses`() {
        val s = ApiClient.json.decodeFromString(StrategiesDto.serializer(), serverStrategies).strategies.single()
        assertEquals("Paper", s.stageLabel)
        assertEquals("live-small", s.request!!.toStage)
        assertEquals("2026-12-21T09:00:00Z", s.request!!.expiresAt)
        assertNull(s.capitalCap)
        val g = ApiClient.json.decodeFromString(GatesDto.serializer(), serverGates)
        assertNull(g.gates.single().value)
        assertEquals("not enough trades", g.gates.single().note)
        assertEquals("- (needs at least 95.0%)", PromotionText.gateLine(g.gates.single()))
    }

    @Test fun `error code comes from the X-Error-Code header`() {
        val e = ApiClient.errorFor(409, """{"detail":"gates not met"}""", errorCode = "gates_not_met")
        assertEquals("gates_not_met", e.code)
        assertEquals("Gates not met", e.message)
    }

    @Test fun `gate text and live words`() {
        val dd = GateDto("drawdown", "Worst drawdown", 0.042, 0.08, comparison = "lte", unit = "ratio", passed = true)
        assertEquals("4.2% (needs at most 8.0%)", PromotionText.gateLine(dd))
        assertEquals("31 days (needs at least 28 days)", PromotionText.gateLine(GateDto("d", value = 31.0, required = 28.0, unit = "days")))
        assertTrue(isLive("live-small"))
        assertFalse(isLive("paper"))
        assertEquals("LIVE", PromotionText.liveConfirmWord("live-small"))
        assertEquals("LIVE FULL", PromotionText.liveConfirmWord("live-full"))
    }

    @Test fun `demo flow request then approve moves one stage`() = runBlocking {
        val demo = DemoPromotion()
        assertTrue(demo.gates("tsmom").ready)
        assertFalse(demo.gates("meanrev").ready)
        val r = demo.requestPromotion("tsmom")
        assertEquals("pending", demo.strategies().first { it.id == "tsmom" }.request!!.status)
        val after = demo.approve("tsmom", r)
        assertEquals("live-small", after.stage)
        assertEquals(0.05, after.capitalCap!!, 0.0)
        assertNull(after.request)
    }

    @Test fun `demo refuses a step up with failing gates`() = runBlocking {
        val ok = runCatching { DemoPromotion().requestPromotion("meanrev") }
        assertTrue(ok.isFailure)
    }
}
