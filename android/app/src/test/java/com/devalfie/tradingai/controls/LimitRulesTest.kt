package com.devalfie.tradingai.controls

import com.devalfie.tradingai.data.ApiClient
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import java.time.Instant
import java.time.ZoneOffset

class LimitRulesTest {
    private val order = LimitDto("max_order_value", "Largest single order", "money", "", ceiling = 10_000.0, value = 3_000.0)
    private val loss = LimitDto("daily_loss_limit_pct", "Daily loss stop", "ratio", "", ceiling = 0.03, value = 0.02)
    private val exposure = LimitDto("max_gross_exposure", "Total exposure", "ratio", "", ceiling = 1.5, value = 1.0)
    private val perDay = LimitDto("max_orders_per_day", "Orders per day", "count", "", ceiling = 200.0, value = 50.0)

    @Test fun `decodes the server's response`() {
        // Shape produced by trading_ai.controls.router (GET /api/v1/controls/limits).
        val text = """{"limits":[{"field":"max_order_value","label":"Largest single order","unit":"money",
            "description":"Biggest order value the engine may send.","ceiling":10000.0,"value":3000.0,
            "pending":{"value":6000.0,"effective_at":"2026-12-21T10:00:00+00:00","requested_by":"device:ab (Pixel)"}}],
            "loosen_delay_minutes":60}"""
        val dto = ApiClient.json.decodeFromString(LimitsDto.serializer(), text)
        assertEquals(60, dto.loosenDelayMinutes)
        assertEquals(6000.0, dto.limits.single().pending!!.value, 0.0)
    }

    @Test fun `display per unit`() {
        assertEquals("2%", LimitRules.display(loss))
        assertEquals("100%", LimitRules.display(exposure))
        assertEquals("50", LimitRules.display(perDay))
        assertTrue(LimitRules.display(order).contains("3,000"))
        assertEquals("2", LimitRules.editText(loss))
        assertEquals("3000", LimitRules.editText(order))
    }

    @Test fun `lower is a tighten, higher a loosen, same is unchanged`() {
        assertEquals(ParsedLimit.Ok(1_000.0, ChangeKind.Tighten), LimitRules.parse(order, "1000"))
        assertEquals(ParsedLimit.Ok(5_000.0, ChangeKind.Loosen), LimitRules.parse(order, "5,000"))
        assertEquals(ParsedLimit.Ok(3_000.0, ChangeKind.Unchanged), LimitRules.parse(order, "3000.00"))
        assertEquals(ParsedLimit.Ok(0.01, ChangeKind.Tighten), LimitRules.parse(loss, "1%"))
        assertEquals(ParsedLimit.Ok(0.025, ChangeKind.Loosen), LimitRules.parse(loss, "2.5"))
    }

    @Test fun `restating the value with a pending increase counts as a tighten (cancels it)`() {
        val pending = order.copy(pending = PendingDto(6_000.0, "2026-12-21T10:00:00Z"))
        assertEquals(ParsedLimit.Ok(3_000.0, ChangeKind.Tighten), LimitRules.parse(pending, "3000"))
    }

    @Test fun `refuses bad input and anything above the ceiling`() {
        listOf("", "abc", "0", "-5").forEach { assertTrue(it, LimitRules.parse(order, it) is ParsedLimit.Invalid) }
        assertTrue(LimitRules.parse(order, "10000.01") is ParsedLimit.Invalid)
        assertTrue(LimitRules.parse(loss, "3.1") is ParsedLimit.Invalid)
        assertTrue(LimitRules.parse(loss, "100") is ParsedLimit.Invalid)
        assertTrue(LimitRules.parse(perDay, "10.5") is ParsedLimit.Invalid)
        assertEquals(ParsedLimit.Ok(1.5, ChangeKind.Loosen), LimitRules.parse(exposure, "150")) // exposure may exceed 100%
    }

    @Test fun `pending label`() {
        val now = Instant.parse("2026-12-21T09:01:00Z")
        assertEquals("in 59 min", LimitRules.pendingLabel("2026-12-21T10:00:00+00:00".replace("+00:00", "Z"), now))
        assertEquals("any moment now", LimitRules.pendingLabel("2026-12-21T09:00:00Z", now))
        assertEquals("at 12:30", LimitRules.pendingLabel("2026-12-21T12:30:00Z", now, ZoneOffset.UTC))
        assertEquals("soon", LimitRules.pendingLabel(null, now))
    }
}
