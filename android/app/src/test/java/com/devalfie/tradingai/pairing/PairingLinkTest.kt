package com.devalfie.tradingai.pairing

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class PairingLinkTest {
    private val x1 = "C5+lpZ7tcVwmwQIMcRtPbsQtWLABXhQzejna0wHFr8M="
    private val x2 = "diGVwiVYbubAI3RW4hB9xU8e/CH2GnkuvVFZE8zmgzI="

    // Exactly what the server's pairing_uri() produces (urlencode of u, c, p).
    private val serverUri = "tradingai://pair?u=https%3A%2F%2Fbox.tail1234.ts.net&c=ABCDE-12345" +
        "&p=C5%2BlpZ7tcVwmwQIMcRtPbsQtWLABXhQzejna0wHFr8M%3D%2CdiGVwiVYbubAI3RW4hB9xU8e%2FCH2GnkuvVFZE8zmgzI%3D"

    @Test fun parsesServerUri() {
        val link = PairingLink.parse(serverUri)
        assertEquals("https://box.tail1234.ts.net", link.baseUrl)
        assertEquals("ABCDE12345", link.code)
        assertEquals(listOf(x1, x2), link.pins)
        assertEquals("box.tail1234.ts.net", link.host)
    }

    @Test fun acceptsDocumentedLongParameterNames() {
        val link = PairingLink.parse(serverUri.replace("?u=", "?url=").replace("&c=", "&code=").replace("&p=", "&pins="))
        assertEquals("https://box.tail1234.ts.net", link.baseUrl)
        assertEquals("ABCDE12345", link.code)
        assertEquals(listOf(x1, x2), link.pins)
    }

    @Test fun rejectsOtherSchemes() {
        listOf("https://evil.example/pair?c=1", "tradingai://other?u=https://a.ts.net&c=ABCDEF", "garbage")
            .forEach { assertTrue(runCatching { PairingLink.parse(it) }.isFailure) }
    }

    @Test fun rejectsHttpServer() {
        assertTrue(runCatching { PairingLink.parse("tradingai://pair?u=http%3A%2F%2Fa.ts.net&c=ABCDE-12345") }.isFailure)
    }

    @Test fun codeNormalisationMatchesServer() {
        assertEquals("AB0DE11345", PairingLink.normalizeCode(" ab0de-il345 "))
        assertEquals("A00DE", PairingLink.normalizeCode("aoOde-x").dropLast(1))
    }

    @Test fun singlePinMeansNoPinning() {
        assertEquals(emptyList<String>(), PairingLink.parsePins(x1))
        assertEquals(emptyList<String>(), PairingLink.parsePins("abc,def"))
        assertEquals(listOf(x1, x2), PairingLink.parsePins("$x1, $x2, junk"))
    }

    @Test fun manualEntryHasNoPins() {
        val link = PairingLink.manual("https://box.tail1.ts.net/", "abcde 12345")
        assertEquals("https://box.tail1.ts.net", link.baseUrl)
        assertTrue(link.pins.isEmpty())
    }

    @Test fun pinsOnlyForTailscaleHosts() {
        assertNotNull(pinnerFor("https://box.tail1.ts.net", listOf(x1, x2)))
        assertNull(pinnerFor("https://my.example.com", listOf(x1, x2)))
        assertNull(pinnerFor("https://box.tail1.ts.net", emptyList()))
    }

    @Test fun pairedDeviceFillsTokenSlotsByScope() {
        val read = PairedDevice("https://a.ts.net", "dev_1", "P", setOf("read"), "tai_x", emptyList()).toServerSettings()
        assertNull(read.controlToken); assertNull(read.fundingToken)
        val all = PairedDevice("https://a.ts.net", "dev_1", "P", setOf("read", "control", "funding"), "tai_x", emptyList()).toServerSettings()
        assertEquals("tai_x", all.controlToken); assertEquals("tai_x", all.fundingToken)
    }
}
