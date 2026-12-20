package com.devalfie.tradingai.update

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json
import java.security.MessageDigest
import java.util.Locale

/**
 * The manifest that scripts/android-release.sh attaches to each `android-v*` GitHub release
 * as `android-update.json`. The app trusts nothing in it on its own: the APK's hash must match
 * and, above all, the APK must be signed with the same key as the app already installed.
 */
@Serializable
data class UpdateManifest(
    @SerialName("package") val packageName: String,
    @SerialName("version_code") val versionCode: Long,
    @SerialName("version_name") val versionName: String,
    @SerialName("apk_url") val apkUrl: String,
    @SerialName("apk_sha256") val apkSha256: String,
    @SerialName("apk_size") val apkSize: Long,
    @SerialName("cert_sha256") val certSha256: String,
    @SerialName("min_sdk") val minSdk: Int = 30,
    val notes: String = "",
)

@Serializable
internal data class GitHubAsset(val name: String, @SerialName("browser_download_url") val url: String)

@Serializable
internal data class GitHubRelease(
    @SerialName("tag_name") val tag: String,
    val draft: Boolean = false,
    val prerelease: Boolean = false,
    val assets: List<GitHubAsset> = emptyList(),
)

/** What a check found, before anything is downloaded. */
sealed interface UpdateCheck {
    data object UpToDate : UpdateCheck
    data class Available(val manifest: UpdateManifest) : UpdateCheck
    /** A newer release exists but can't replace this copy (signed by another key, newer Android). */
    data class Blocked(val manifest: UpdateManifest, val reason: String) : UpdateCheck
}

/** Pure rules for finding, checking and verifying updates (unit-tested, no Android calls). */
object UpdateLogic {
    const val REPO = "devalfie/trading-ai"
    const val RELEASES_URL = "https://api.github.com/repos/$REPO/releases?per_page=30"
    const val TAG_PREFIX = "android-v"
    const val MANIFEST_ASSET = "android-update.json"
    /** Downloads only from this repository's own release files (GitHub redirects to its CDN). */
    const val DOWNLOAD_PREFIX = "https://github.com/$REPO/releases/download/"
    const val MAX_APK_BYTES = 80L * 1024 * 1024

    private val json = Json { ignoreUnknownKeys = true; explicitNulls = false }

    /** URL of the manifest in the newest published `android-v*` release, or null if there is none. */
    fun manifestUrl(releasesJson: String): String? {
        val releases = json.decodeFromString<List<GitHubRelease>>(releasesJson)
        return releases.asSequence()
            .filter { !it.draft && !it.prerelease && it.tag.startsWith(TAG_PREFIX) }
            .mapNotNull { r -> r.assets.firstOrNull { it.name == MANIFEST_ASSET }?.url }
            .firstOrNull { it.startsWith(DOWNLOAD_PREFIX) }
    }

    fun parseManifest(text: String): UpdateManifest = json.decodeFromString(UpdateManifest.serializer(), text)

    /**
     * Compare a manifest with the installed app. [installedCerts] are the SHA-256 digests
     * (hex) of the installed app's signing certificates.
     */
    fun check(
        manifest: UpdateManifest,
        packageName: String,
        installedCode: Long,
        installedCerts: Set<String>,
        sdkInt: Int,
    ): UpdateCheck {
        if (manifest.packageName != packageName || manifest.versionCode <= installedCode) return UpdateCheck.UpToDate
        if (!manifest.apkUrl.startsWith(DOWNLOAD_PREFIX) || !manifest.apkUrl.endsWith(".apk")) {
            return UpdateCheck.Blocked(manifest, "The update's download link isn't one of this app's release files.")
        }
        if (manifest.apkSize !in 1..MAX_APK_BYTES || !isSha256(manifest.apkSha256)) {
            return UpdateCheck.Blocked(manifest, "The update's details are malformed.")
        }
        if (normalize(manifest.certSha256) !in installedCerts.map(::normalize)) {
            return UpdateCheck.Blocked(
                manifest,
                "Version ${manifest.versionName} is signed with a different key than this copy. " +
                    "If this is a test (debug) build, install the signed release once by hand; after that it updates itself.",
            )
        }
        if (sdkInt < manifest.minSdk) {
            return UpdateCheck.Blocked(manifest, "Version ${manifest.versionName} needs a newer Android version.")
        }
        return UpdateCheck.Available(manifest)
    }

    /**
     * Final check on the downloaded file, just before handing it to the system installer.
     * Returns null when it is safe to install, otherwise the reason it isn't.
     * [archiveCerts] are the APK's current signers; [archiveHistory] its signing-key history
     * (key rotation), which may contain the installed key instead.
     */
    fun verifyDownload(
        manifest: UpdateManifest,
        fileSha256: String,
        fileSize: Long,
        archivePackage: String?,
        archiveCode: Long?,
        archiveCerts: Set<String>,
        archiveHistory: Set<String>,
        packageName: String,
        installedCode: Long,
        installedCerts: Set<String>,
    ): String? {
        if (fileSize != manifest.apkSize || normalize(fileSha256) != normalize(manifest.apkSha256)) {
            return "The download is damaged or was changed (checksum mismatch)."
        }
        if (archivePackage != packageName) return "The download isn't this app."
        if (archiveCode == null || archiveCode != manifest.versionCode || archiveCode <= installedCode) {
            return "The download's version doesn't match the release."
        }
        if (archiveCerts.isEmpty()) return "The download isn't signed."
        val installed = installedCerts.map(::normalize).toSet()
        val signers = (archiveCerts + archiveHistory).map(::normalize).toSet()
        if (installed.isEmpty() || installed.none { it in signers }) {
            return "The download is signed by a different key than this app. Not installing it."
        }
        return null
    }

    fun sha256Hex(bytes: ByteArray): String = hex(MessageDigest.getInstance("SHA-256").digest(bytes))

    fun hex(bytes: ByteArray): String = bytes.joinToString("") { "%02x".format(it) }

    /** Accepts "AB:CD:…" (keytool, apksigner) or plain hex, any case. */
    fun normalize(digest: String): String = digest.replace(":", "").trim().lowercase(Locale.ROOT)

    private fun isSha256(value: String) = normalize(value).matches(Regex("[0-9a-f]{64}"))
}
