package com.devalfie.tradingai.update

import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInfo
import android.content.pm.PackageInstaller
import android.content.pm.PackageManager
import android.content.pm.Signature
import android.net.Uri
import android.os.Build
import android.provider.Settings
import com.devalfie.tradingai.BuildConfig
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.OkHttpClient
import okhttp3.Request
import java.io.File
import java.io.IOException
import java.security.MessageDigest
import java.util.concurrent.TimeUnit

/**
 * Checks GitHub Releases for a newer signed APK, downloads it, verifies it and hands it to the
 * system installer. The only host contacted is GitHub (api.github.com, github.com and its file
 * CDN); nothing about the account or server is sent. Android itself also refuses an update
 * signed by another key; checking first gives a clear message instead of a cryptic failure.
 */
class Updater(private val context: Context, private val http: OkHttpClient = defaultClient()) {

    suspend fun check(): UpdateCheck = withContext(Dispatchers.IO) {
        val manifestUrl = UpdateLogic.manifestUrl(get(UpdateLogic.RELEASES_URL, 2_000_000))
            ?: return@withContext UpdateCheck.UpToDate
        val manifest = UpdateLogic.parseManifest(get(manifestUrl, 64_000))
        UpdateLogic.check(manifest, context.packageName, installedCode(), installedCerts(), Build.VERSION.SDK_INT)
    }

    /** Download to app-private cache, checking size and SHA-256 as it streams. */
    suspend fun download(manifest: UpdateManifest, onProgress: (Float) -> Unit = {}): File = withContext(Dispatchers.IO) {
        val dir = File(context.cacheDir, "updates").apply { mkdirs() }
        dir.listFiles()?.forEach { it.delete() } // one update at a time
        val file = File(dir, "update-${manifest.versionCode}.apk")
        val digest = MessageDigest.getInstance("SHA-256")
        http.newCall(Request.Builder().url(manifest.apkUrl).build()).execute().use { response ->
            if (!response.isSuccessful) throw IOException("Download failed (HTTP ${response.code})")
            val body = response.body ?: throw IOException("Empty download")
            var total = 0L
            body.byteStream().use { input ->
                file.outputStream().use { out ->
                    val buf = ByteArray(64 * 1024)
                    while (true) {
                        val n = input.read(buf)
                        if (n < 0) break
                        total += n
                        if (total > manifest.apkSize) throw IOException("The download is larger than announced.")
                        digest.update(buf, 0, n)
                        out.write(buf, 0, n)
                        onProgress(total.toFloat() / manifest.apkSize)
                    }
                }
            }
        }
        val problem = verify(manifest, file, UpdateLogic.hex(digest.digest()))
        if (problem != null) {
            file.delete()
            throw SecurityException(problem)
        }
        file
    }

    private fun verify(manifest: UpdateManifest, file: File, sha256: String): String? {
        val archive = context.packageManager.getPackageArchiveInfo(file.path, PackageManager.GET_SIGNING_CERTIFICATES)
        val signing = archive?.signingInfo
        return UpdateLogic.verifyDownload(
            manifest = manifest,
            fileSha256 = sha256,
            fileSize = file.length(),
            archivePackage = archive?.packageName,
            archiveCode = archive?.longVersionCode,
            archiveCerts = signing?.apkContentsSigners.digests(),
            archiveHistory = if (signing != null && !signing.hasMultipleSigners()) signing.signingCertificateHistory.digests() else emptySet(),
            packageName = context.packageName,
            installedCode = installedCode(),
            installedCerts = installedCerts(),
        )
    }

    /** False until the user allows "Install unknown apps" for Trading AI; see [installPermissionIntent]. */
    fun canInstall(): Boolean = context.packageManager.canRequestPackageInstalls()

    fun installPermissionIntent(): Intent =
        Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:${context.packageName}"))

    /** Starts the system installer; Android shows its own confirmation screen. */
    suspend fun install(file: File) = withContext(Dispatchers.IO) {
        val installer = context.packageManager.packageInstaller
        val params = PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL).apply {
            setAppPackageName(context.packageName)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_NOT_REQUIRED)
            }
        }
        val id = installer.createSession(params)
        installer.openSession(id).use { session ->
            session.openWrite("base.apk", 0, file.length()).use { out ->
                file.inputStream().use { it.copyTo(out) }
                session.fsync(out)
            }
            val status = PendingIntent.getBroadcast(
                context, id,
                Intent(context, UpdateInstallReceiver::class.java),
                PendingIntent.FLAG_MUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
            )
            session.commit(status.intentSender)
        }
    }

    private fun installedInfo(): PackageInfo =
        context.packageManager.getPackageInfo(context.packageName, PackageManager.GET_SIGNING_CERTIFICATES)

    private fun installedCode(): Long = installedInfo().longVersionCode

    private fun installedCerts(): Set<String> {
        val signing = installedInfo().signingInfo ?: return emptySet()
        return if (signing.hasMultipleSigners()) signing.apkContentsSigners.digests() else signing.signingCertificateHistory.digests()
    }

    private fun get(url: String, maxBytes: Int): String {
        val request = Request.Builder().url(url)
            .header("Accept", "application/vnd.github+json")
            .header("User-Agent", "trading-ai-android/${BuildConfig.VERSION_NAME}")
            .build()
        http.newCall(request).execute().use { response ->
            if (!response.isSuccessful) throw IOException("Update check failed (HTTP ${response.code})")
            val body = response.body ?: throw IOException("Empty response")
            if (body.contentLength() > maxBytes) throw IOException("Response too large")
            val bytes = body.byteStream().use { it.readNBytes(maxBytes + 1) }
            if (bytes.size > maxBytes) throw IOException("Response too large")
            return String(bytes, Charsets.UTF_8)
        }
    }

    companion object {
        fun defaultClient(): OkHttpClient = OkHttpClient.Builder()
            .connectTimeout(15, TimeUnit.SECONDS)
            .readTimeout(60, TimeUnit.SECONDS)
            .followSslRedirects(false) // never drop from HTTPS to HTTP
            .build()

        private fun Array<Signature>?.digests(): Set<String> =
            this?.map { UpdateLogic.sha256Hex(it.toByteArray()) }?.toSet() ?: emptySet()
    }
}

/** Receives the installer's status; when Android needs the user to confirm, shows its screen. */
class UpdateInstallReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        when (intent.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE)) {
            PackageInstaller.STATUS_PENDING_USER_ACTION -> {
                @Suppress("DEPRECATION")
                val confirm = intent.getParcelableExtra<Intent>(Intent.EXTRA_INTENT) ?: return
                context.startActivity(confirm.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
            }
            else -> Unit // success restarts the app; failures show when the user checks again
        }
    }
}
