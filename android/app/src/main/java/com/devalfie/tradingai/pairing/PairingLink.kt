package com.devalfie.tradingai.pairing

import java.net.URI
import java.net.URLDecoder
import java.util.Base64

/**
 * What the server's QR code holds:
 *
 *     tradingai://pair?u=<https url of the API>&c=<one-time code>&p=<pin>,<pin>
 *
 * [pins] are base64 SHA-256 hashes of certificate public keys (SPKI). The server sends the
 * Let's Encrypt ISRG Root X1/X2 pins by default: `tailscale serve` leaf certificates renew
 * every ~60 days, so only the roots are stable enough to pin.
 *
 * Plain JVM code (no android.net.Uri) so it is unit-tested without a device.
 */
data class PairingLink(val baseUrl: String, val code: String, val pins: List<String>) {

    /** Host shown to the user before pairing, so a planted QR pointing elsewhere is noticed. */
    val host: String get() = URI(baseUrl).host

    companion object {
        const val SCHEME = "tradingai"
        const val MIN_PINS = 2

        /** Parses a scanned QR / deep link. Throws [IllegalArgumentException] with a readable message. */
        fun parse(text: String): PairingLink {
            val uri = runCatching { URI(text.trim()) }.getOrElse { throw IllegalArgumentException("That QR code isn't a trading-ai pairing code.") }
            require(uri.scheme.equals(SCHEME, ignoreCase = true) && uri.authority.equals("pair", ignoreCase = true)) {
                "That QR code isn't a trading-ai pairing code."
            }
            val query = parseQuery(uri.rawQuery.orEmpty())
            // The server writes u/c/p (short, for a smaller QR); docs/mobile-api.md says url/code/pins.
            val url = validateBaseUrl(query["u"] ?: query["url"] ?: throw IllegalArgumentException("The pairing code has no server address."))
            val code = normalizeCode(query["c"] ?: query["code"] ?: throw IllegalArgumentException("The pairing code has no one-time code."))
            val pins = parsePins(query["p"] ?: query["pins"] ?: "")
            return PairingLink(url, code, pins)
        }

        /** For manual entry: the user types the server address and the code printed under the QR. */
        fun manual(baseUrl: String, code: String): PairingLink =
            PairingLink(validateBaseUrl(baseUrl), normalizeCode(code), emptyList())

        fun validateBaseUrl(raw: String): String {
            val url = raw.trim().trimEnd('/')
            val uri = runCatching { URI(url) }.getOrNull()
            require(uri != null && uri.scheme == "https" && !uri.host.isNullOrBlank()) {
                "The server address must start with https://"
            }
            require(uri.rawQuery == null && uri.rawFragment == null && uri.rawUserInfo == null) {
                "The server address must not contain a query, fragment or login."
            }
            return url
        }

        /** Same rules as the server: case, spaces and dashes don't matter; O→0, I/L→1. */
        fun normalizeCode(raw: String): String {
            val cleaned = raw.uppercase().filter { it.isLetterOrDigit() }
                .map { when (it) { 'O' -> '0'; 'I', 'L' -> '1'; else -> it } }
                .joinToString("")
            require(cleaned.length in 6..32) { "The code should look like ABCDE-12345." }
            return cleaned
        }

        /** Keeps only well-formed pins. Fewer than [MIN_PINS] valid pins means "don't pin" (never brick the app). */
        fun parsePins(raw: String): List<String> {
            val pins = raw.split(',').map { it.trim() }.filter { it.isNotEmpty() && isPin(it) }.distinct()
            return if (pins.size >= MIN_PINS) pins else emptyList()
        }

        fun isPin(pin: String): Boolean =
            runCatching { Base64.getDecoder().decode(pin).size == 32 }.getOrDefault(false)

        private fun parseQuery(raw: String): Map<String, String> =
            raw.split('&').filter { it.isNotEmpty() }.associate { part ->
                val (k, v) = part.split('=', limit = 2).let { it[0] to it.getOrElse(1) { "" } }
                URLDecoder.decode(k, "UTF-8") to URLDecoder.decode(v, "UTF-8")
            }
    }
}
