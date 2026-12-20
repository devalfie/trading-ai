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
