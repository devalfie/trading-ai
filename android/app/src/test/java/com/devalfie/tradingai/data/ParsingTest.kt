package com.devalfie.tradingai.data

import kotlinx.serialization.builtins.ListSerializer
import kotlinx.serialization.json.JsonPrimitive
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** Server responses copied from docs/mobile-api.md and src/trading_ai/api/schemas.py. */
class ParsingTest {
    private val json = ApiClient.json

    @Test fun performanceWithNullsAndUnknownFields() {
        val p = json.decodeFromString(
            Performance.serializer(),
            """{"range":"all","start_equity":null,"end_equity":null,"net_deposits":0.0,"total_pnl":0.0,
               "total_return":0.0,"realised_pnl":0.0,"trades":0,"win_rate":0.0,"avg_win":0.0,"avg_loss":0.0,
               "profit_factor":null,"expectancy":0.0,"best_trade":null,"worst_trade":null,"max_drawdown":0.0,
               "sharpe":null,"sortino":null,"days":0,"exposure":[],"as_of":"2026-12-20T10:00:00Z","new_field":1}""",
        )
        assertNull(p.profitFactor)
        assertNull(p.sharpe)
        assertEquals(0, p.trades)
    }

    @Test fun riskWithFreeFormLimits() {
        val r = json.decodeFromString(
            RiskStatus.serializer(),
            """{"limits":{"max_order_value":25000.0,"max_daily_loss_pct":0.03,"allow_short":false,"note":null},
               "orders_last_minute":1,"orders_today":7,"gross_exposure":40436.0,
               "circuit_breaker":{"tripped":true,"reason":"daily loss","tripped_at":"2026-12-20T09:00:00Z",
                 "daily_loss_pct":0.031,"drawdown_pct":0.05,"day_start_equity":100000.0,"peak_equity":null},
               "recent_rejections":[{"at":"2026-12-20T09:00:00Z","symbol":"TSLA","side":"buy","quantity":300,
                 "check":"max_order_value","reason":"too big"}],"as_of":"2026-12-20T10:00:00Z"}""",
        )
        assertTrue(r.circuitBreaker.tripped)
        assertEquals(1, r.recentRejections.size)
        assertEquals("25,000", Format.limitValue("max_order_value", r.limits.getValue("max_order_value")))
        assertEquals("3.0%", Format.limitValue("max_daily_loss_pct", r.limits.getValue("max_daily_loss_pct")))
        assertEquals("off", Format.limitValue("allow_short", r.limits.getValue("allow_short")))
        assertEquals("off", Format.limitValue("note", r.limits.getValue("note")))
        assertEquals("0.25", Format.limitValue("x", JsonPrimitive(0.25)))
    }

    @Test fun activityAndDailyPnl() {
        val feed = json.decodeFromString(
            ListSerializer(ActivityEntry.serializer()),
            """[{"id":42,"at":"2026-12-20T09:59:00Z","kind":"blocked","level":"warning","message":"Blocked","symbol":null}]""",
        )
        assertEquals(42L, feed.single().id)
        val days = json.decodeFromString(
            ListSerializer(DailyPnl.serializer()),
            """[{"date":"2026-12-19","start_equity":101200.0,"end_equity":101650.0,"net_flows":0.0,
                "pnl":450.0,"pnl_pct":0.0044,"realised_pnl":310.0,"trades":2}]""",
        )
        assertEquals(450.0, days.single().pnl, 0.0)
    }

    @Test fun fundingSummaryAndTransfers() {
        val f = json.decodeFromString(
            FundingSummary.serializer(),
            """{"currency":"USD","provider":"manual","manual_url":"https://app.alpaca.markets","transfers_enabled":true,
               "available_to_withdraw":1000.5,"pending_deposits":0.0,"pending_withdrawals":250.0,"net_deposited":5000.0,
               "withdrawn_today":0.0,"limits":{"max_transfer_cents":1000000,"max_pending":3},
               "accounts":[{"account_id":"ba_1","label":"Main","last4":"4821","withdrawals_allowed_from":"2026-12-01T00:00:00Z"}],
               "as_of":"2026-12-20T10:00:00Z"}""",
        )
        assertEquals("manual", f.provider)
        assertEquals("4821", f.accounts.single().last4)
        val created = json.decodeFromString(
            TransferCreated.serializer(),
            """{"transfer":{"transfer_id":"tr_1","direction":"withdrawal","amount":250.0,"currency":"USD",
               "bank_account_id":"ba_1","status":"awaiting_confirmation","created_at":"2026-12-20T10:00:00Z",
               "updated_at":"2026-12-20T10:00:00Z","confirm_by":"2026-12-20T10:10:00Z","provider":"manual",
               "failure_reason":null},"challenge":"abc"}""",
        )
        assertEquals("abc", created.challenge)
        assertEquals("awaiting_confirmation", created.transfer.status)
    }

    @Test fun requestBodiesUseDecimalStrings() {
        val body = json.encodeToString(TransferRequestBody.serializer(), TransferRequestBody("withdrawal", "250.00", "ba_1", "k-1"))
        assertEquals("""{"direction":"withdrawal","amount":"250.00","bank_account_id":"ba_1","idempotency_key":"k-1"}""", body)
        assertEquals("""{"confirm":"KILL","reason":"r"}""", json.encodeToString(KillBody.serializer(), KillBody("KILL", "r")))
    }

    @Test fun errorMessagesUseServerDetail() {
        val e = ApiClient.errorFor(403, """{"detail":"amount doesn't match","code":"confirmation_mismatch"}""")
        assertEquals("Amount doesn't match", e.message)
        assertEquals("confirmation_mismatch", e.code)
        assertEquals("The server refused the API token (invalid token).", ApiClient.errorFor(401, """{"detail":"invalid token"}""").message)
        assertEquals("Server error 500.", ApiClient.errorFor(500, "<html>").message)
        // FastAPI validation errors have a list as detail: fall back to a plain message
        assertEquals("The server refused that value.", ApiClient.errorFor(422, """{"detail":[{"loc":["body"]}]}""").message)
        assertNull(ApiClient.errorFor(404, null).code)
    }

    @Test fun rateLimitSaysHowLongToWait() {
        val e = ApiClient.errorFor(429, """{"detail":"rate limited"}""", "30")
        assertEquals("Too many attempts. Try again in 30s.", e.message)
        assertEquals(30L, e.retryAfterSeconds)
        assertEquals("Too many attempts. Wait a minute and try again.", ApiClient.errorFor(429, null, "soon").message)
        assertNull(ApiClient.errorFor(429, null, "soon").retryAfterSeconds)
        assertEquals("That request was too large for the server.", ApiClient.errorFor(413, null).message)
    }

    @Test fun snapshotRoundTripsForTheOfflineCache() {
        val s = kotlinx.coroutines.runBlocking { DemoRepository().snapshot("1w") }
        val text = json.encodeToString(Snapshot.serializer(), s)
        val back = json.decodeFromString(Snapshot.serializer(), text)
        assertEquals(s, back)
        assertTrue(back.analyticsAvailable)
        assertFalse(back.copy(equity = null, dailyPnl = null, performance = null).analyticsAvailable)
    }
}
