package com.devalfie.tradingai.data

import kotlinx.coroutines.runBlocking
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.Response
import okhttp3.ResponseBody.Companion.toResponseBody
import org.junit.Assert.assertEquals
import org.junit.Test

/** The addresses the client really asks for. Nothing goes over the network. */
class ApiClientUrlTest {

    private fun asked(baseUrl: String, call: suspend (ApiClient) -> Unit): String {
        var url = ""
        val http = OkHttpClient.Builder().addInterceptor { chain ->
            url = chain.request().url.toString()
            Response.Builder().request(chain.request()).protocol(Protocol.HTTP_1_1).code(404).message("Not Found")
                .body("".toResponseBody()).build()
        }.build()
        runBlocking { runCatching { call(ApiClient(baseUrl, "token", http = http)) } }
        return url
    }

    @Test
    fun `no double slash, with or without a trailing one in the address`() {
        for (base in listOf("https://box.example.ts.net", "https://box.example.ts.net/")) {
            assertEquals("https://box.example.ts.net/api/v1/status", asked(base) { it.status() })
            assertEquals("https://box.example.ts.net/healthz", asked(base) { it.engineAlive() })
        }
    }

    @Test
    fun `a path in front of the API is kept`() {
        assertEquals("https://box.example.com/trading/api/v1/status", asked("https://box.example.com/trading/") { it.status() })
    }

    @Test(expected = IllegalArgumentException::class)
    fun `plain http is refused`() {
        ApiClient("http://box.example.com", "token")
    }
}
