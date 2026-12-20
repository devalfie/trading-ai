package com.devalfie.tradingai.update

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class UpdateLogicTest {
    private val pkg = "com.devalfie.tradingai"
    private val cert = "8e78ba54cc6b12c6b1d5b8ffa61209e4bc6d38056e09da31697454caffca59fb"
    private val other = "1111111111111111111111111111111111111111111111111111111111111111"
    private val apkSha = "a".repeat(64)
    private val base = UpdateLogic.DOWNLOAD_PREFIX

    private fun manifest(code: Long = 11, url: String = "${base}android-v1.0.1/trading-ai-viewer-1.0.1.apk", certSha: String = cert) =
        UpdateManifest(pkg, code, "1.0.1", url, apkSha, 12_000_000, certSha)

    @Test fun `picks newest published android release with a manifest`() {
        val json = """
            [
              {"tag_name":"android-v1.1.0","draft":true,"assets":[{"name":"android-update.json","browser_download_url":"${base}android-v1.1.0/android-update.json"}]},
              {"tag_name":"android-v1.0.2","prerelease":true,"assets":[{"name":"android-update.json","browser_download_url":"${base}android-v1.0.2/android-update.json"}]},
              {"tag_name":"v2.0.0","assets":[{"name":"android-update.json","browser_download_url":"${base}v2.0.0/android-update.json"}]},
              {"tag_name":"android-v1.0.1","assets":[{"name":"notes.txt","browser_download_url":"x"},{"name":"android-update.json","browser_download_url":"${base}android-v1.0.1/android-update.json","size":300}]},
              {"tag_name":"android-v1.0.0","assets":[{"name":"android-update.json","browser_download_url":"${base}android-v1.0.0/android-update.json"}]}
            ]
        """.trimIndent()
        assertEquals("${base}android-v1.0.1/android-update.json", UpdateLogic.manifestUrl(json))
    }

    @Test fun `ignores manifests hosted anywhere else`() {
        val json = """[{"tag_name":"android-v9","assets":[{"name":"android-update.json","browser_download_url":"https://evil.example/android-update.json"}]}]"""
        assertNull(UpdateLogic.manifestUrl(json))
        assertNull(UpdateLogic.manifestUrl("[]"))
    }

    @Test fun `parses the manifest written by the release script`() {
        val text = """{"package":"$pkg","version_code":11,"version_name":"1.0.1","apk_url":"${base}android-v1.0.1/trading-ai-viewer-1.0.1.apk",
            "apk_sha256":"$apkSha","apk_size":12000000,"cert_sha256":"$cert","min_sdk":30,"notes":"","future_field":1}"""
        assertEquals(manifest(), UpdateLogic.parseManifest(text))
    }

    @Test fun `newer release signed by the same key is available`() {
        val r = UpdateLogic.check(manifest(), pkg, 10, setOf(cert), 34)
        assertTrue(r is UpdateCheck.Available)
    }

    @Test fun `same or older version is up to date, as is another package`() {
        assertEquals(UpdateCheck.UpToDate, UpdateLogic.check(manifest(code = 10), pkg, 10, setOf(cert), 34))
        assertEquals(UpdateCheck.UpToDate, UpdateLogic.check(manifest(code = 9), pkg, 10, setOf(cert), 34))
        assertEquals(UpdateCheck.UpToDate, UpdateLogic.check(manifest().copy(packageName = "x.y"), pkg, 10, setOf(cert), 34))
    }

    @Test fun `different key is blocked with a debug-build hint`() {
        val r = UpdateLogic.check(manifest(), pkg, 10, setOf(other), 34)
        assertTrue(r is UpdateCheck.Blocked && r.reason.contains("different key"))
    }

    @Test fun `colon and uppercase fingerprints match`() {
        val colon = cert.uppercase().chunked(2).joinToString(":")
        assertTrue(UpdateLogic.check(manifest(certSha = colon), pkg, 10, setOf(cert), 34) is UpdateCheck.Available)
    }

    @Test fun `download links outside this repo's releases are blocked`() {
        listOf(
            "https://evil.example/app.apk",
            "http://github.com/devalfie/trading-ai/releases/download/a/app.apk",
            "https://github.com/someone/trading-ai/releases/download/a/app.apk",
            "${base}android-v1/app.zip",
        ).forEach { url ->
            assertTrue(url, UpdateLogic.check(manifest(url = url), pkg, 10, setOf(cert), 34) is UpdateCheck.Blocked)
        }
    }

    @Test fun `malformed size or hash and too-new Android are blocked`() {
        assertTrue(UpdateLogic.check(manifest().copy(apkSize = 0), pkg, 10, setOf(cert), 34) is UpdateCheck.Blocked)
        assertTrue(UpdateLogic.check(manifest().copy(apkSize = UpdateLogic.MAX_APK_BYTES + 1), pkg, 10, setOf(cert), 34) is UpdateCheck.Blocked)
        assertTrue(UpdateLogic.check(manifest().copy(apkSha256 = "abc"), pkg, 10, setOf(cert), 34) is UpdateCheck.Blocked)
        assertTrue(UpdateLogic.check(manifest().copy(minSdk = 40), pkg, 10, setOf(cert), 34) is UpdateCheck.Blocked)
    }

    private fun verify(
        sha: String = apkSha, size: Long = 12_000_000, archivePkg: String? = pkg, archiveCode: Long? = 11,
        certs: Set<String> = setOf(cert), history: Set<String> = emptySet(), installed: Set<String> = setOf(cert),
    ) = UpdateLogic.verifyDownload(manifest(), sha, size, archivePkg, archiveCode, certs, history, pkg, 10, installed)

    @Test fun `verified download passes`() = assertNull(verify())

    @Test fun `download checks reject every mismatch`() {
        assertNotNull(verify(sha = "b".repeat(64)))
        assertNotNull(verify(size = 11_999_999))
        assertNotNull(verify(archivePkg = "com.evil"))
        assertNotNull(verify(archivePkg = null)) // not a parseable APK
        assertNotNull(verify(archiveCode = 12)) // not what the manifest promised
        assertNotNull(verify(archiveCode = null))
        assertNotNull(verify(certs = emptySet()))
        assertNotNull(verify(certs = setOf(other)))
        assertNotNull(verify(installed = emptySet()))
    }

    @Test fun `rotated key is accepted when history contains the installed key`() {
        assertNull(verify(certs = setOf(other), history = setOf(cert, other)))
    }

    @Test fun `sha256 helper matches a known vector`() {
        assertEquals(
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            UpdateLogic.sha256Hex("abc".toByteArray()),
        )
    }
}
