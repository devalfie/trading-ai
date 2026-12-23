package com.devalfie.tradingai.data

import com.devalfie.tradingai.pairing.DeviceInfo
import com.devalfie.tradingai.pairing.PairResponse
import kotlinx.serialization.KSerializer
import kotlinx.serialization.builtins.ListSerializer
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test

/**
 * API contract (phase 2 X1). The server writes real responses to
 * app/src/test/resources/contract/ with `python scripts/export_openapi.py`; this test decodes
 * every one with the app's own models, so a server change that breaks the app fails here.
 *
 * Two checks per snapshot:
 *  1. it decodes with ApiClient.json (what the app really uses), and
 *  2. strict field check: every field the app's model declares is present in the server's
 *     response. ApiClient.json falls back to defaults for missing fields, so without this a
 *     renamed or dropped server field would silently show as 0 / empty on the phone.
 */
class ContractSnapshotTest {

    private val json = ApiClient.json
    private val withDefaults = Json(from = ApiClient.json) { encodeDefaults = true }

    /** App fields the server is allowed to leave out (documented as optional). "model.field". */
    private val optionalFields = setOf<String>()

    private fun snapshot(name: String): String {
        val stream = javaClass.classLoader!!.getResourceAsStream("contract/$name.json")
            ?: error("missing snapshot contract/$name.json: run scripts/export_openapi.py")
        return stream.bufferedReader().use { it.readText() }
    }

    private fun <T> check(name: String, serializer: KSerializer<T>): T {
        val text = snapshot(name)
        val decoded = try {
            json.decodeFromString(serializer, text)
        } catch (e: Exception) {
            fail("contract/$name.json no longer decodes as ${serializer.descriptor.serialName}: ${e.message}")
            throw e
        }
        val server = json.parseToJsonElement(text)
        val app = withDefaults.encodeToJsonElement(serializer, decoded)
        val missing = mutableListOf<String>()
        missingFields(app, server, serializer.descriptor.serialName.substringAfterLast('.'), missing)
        assertTrue(
            "contract/$name.json: the app expects fields the server doesn't send: $missing",
            missing.isEmpty(),
        )
        return decoded
    }

    /** Walks the app's encoding and records object keys absent from the server's JSON. */
    private fun missingFields(app: JsonElement, server: JsonElement, path: String, out: MutableList<String>) {
        when {
            app is JsonObject && server is JsonObject -> for ((key, value) in app) {
                val serverValue = server[key]
                if (serverValue == null) {
                    if ("$path.$key" !in optionalFields) out += "$path.$key"
                } else if (serverValue !is JsonNull) {
                    missingFields(value, serverValue, "$path.$key", out)
                }
            }
            app is JsonArray && server is JsonArray ->
                app.zip(server).forEach { (a, s) -> missingFields(a, s, "$path[]", out) }
        }
    }

    @Test fun account() {
        val a = check("account", AccountSummary.serializer())
        assertTrue(a.accountId.isNotBlank())
    }

    @Test fun positions() {
        val p = check("positions", ListSerializer(PositionDto.serializer()))
        assertTrue("seeded server has an open position", p.isNotEmpty())
    }

    @Test fun trades() {
        val page = check("trades", TradesPage.serializer())
        assertTrue("seeded server has a closed trade", page.items.isNotEmpty())
    }

    @Test fun status() { check("status", StatusDto.serializer()) }

    @Test fun controlPauseAndResume() {
        assertTrue(check("control_pause", StatusDto.serializer()).paused)
        assertFalse(check("control_resume", StatusDto.serializer()).paused)
    }

    @Test fun risk() { check("risk", RiskStatus.serializer()) }

    @Test fun equity() {
        assertTrue(check("equity", EquityCurve.serializer()).points.isNotEmpty())
    }

    @Test fun dailyPnl() { check("pnl_daily", ListSerializer(DailyPnl.serializer())) }

    @Test fun performance() { check("performance", Performance.serializer()) }

    @Test fun forward() {
        assertEquals("no_record", check("forward", ForwardDto.serializer()).status)
    }

    @Test fun activity() {
        assertTrue(check("activity", ListSerializer(ActivityEntry.serializer())).isNotEmpty())
    }

    @Test fun funding() { check("funding", FundingSummary.serializer()) }

    @Test fun fundingTransfers() {
        val transfers = check("funding_transfers", ListSerializer(Transfer.serializer()))
        // v1.2 settlement fields: the strict field check above fails if the server drops them;
        // here, their values must be ones the app knows how to show.
        transfers.forEach { t ->
            assertTrue("settled_by=${t.settledBy}", t.settledBy in setOf(null, "auto", "manual"))
            if (t.settledBy == "auto") assertTrue("auto settlement names the broker activity", t.matchedActivityId != null)
        }
    }

    @Test fun transferCreated() {
        assertTrue(check("funding_transfer_created", TransferCreated.serializer()).challenge.isNotBlank())
    }

    @Test fun transferConfirmed() { check("funding_transfer_confirmed", Transfer.serializer()) }

    /** Pairing responses (v1.2). Checked when the export script provides them. */
    @Test fun pairingSnapshotsIfPresent() {
        optionalSnapshot("pair")?.let {
            val p = check("pair", com.devalfie.tradingai.pairing.PairResponse.serializer())
            assertTrue(p.token.isNotBlank())
            assertTrue(p.scopes.all { s -> s in setOf("read", "control", "funding") })
        }
        optionalSnapshot("devices")?.let {
            check("devices", ListSerializer(com.devalfie.tradingai.pairing.DeviceInfo.serializer()))
        }
    }

    private fun optionalSnapshot(name: String): String? =
        javaClass.classLoader!!.getResource("contract/$name.json")?.let { snapshot(name) }

    @Test fun pair() {
        val p = check("pair", PairResponse.serializer())
        assertTrue(p.token.isNotBlank() && "read" in p.scopes)
    }

    @Test fun devices() {
        val list = check("devices", ListSerializer(DeviceInfo.serializer()))
        assertTrue("the calling device is marked current", list.any { it.current })
    }

    @Test fun errorBodyBecomesApiException() {
        val snap = json.parseToJsonElement(snapshot("error_confirmation_mismatch")).jsonObject
        val status = snap.getValue("status").jsonPrimitive.content.toInt()
        val err = ApiClient.errorFor(status, snap.getValue("body").toString())
        assertEquals(403, err.status)
        assertEquals("confirmation_mismatch", err.code)
        assertTrue(err.message!!.isNotBlank())
    }

    @Test fun everySnapshotIsCovered() {
        val covered = setOf(
            "account", "positions", "trades", "status", "control_pause", "control_resume", "risk",
            "equity", "pnl_daily", "performance", "activity", "funding", "funding_transfers",
            "funding_transfer_created", "funding_transfer_confirmed", "error_confirmation_mismatch",
            "pair", "devices", "forward",
        )
        val dir = javaClass.classLoader!!.getResource("contract")
            ?: error("no contract snapshots on the test classpath")
        val present = java.io.File(dir.toURI()).listFiles()!!
            .filter { it.extension == "json" }.map { it.nameWithoutExtension }.toSet()
        assertEquals("add a check for each new snapshot", emptySet<String>(), present - covered)
    }

}
